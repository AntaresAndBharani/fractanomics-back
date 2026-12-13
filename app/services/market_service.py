from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from app.cache import CacheResult, TtlStaleCache
from app.instruments import CORE_INSTRUMENTS, InstrumentSpec, get_instrument
from app.models import (
    CURRENT_SCHEMA_VERSION,
    Candle,
    CandlesResponse,
    DailyHistorySnapshot,
    InstrumentSummary,
    Interval,
    MarketsResponse,
)
from app.providers.base import MarketDataProvider, ProviderError, QuoteSnapshot
from app.providers.quality import annotate_daily_candles
from app.providers.resample import resample_daily_candles
from app.storage import CandleStore, CandleStoreError, NullCandleStore

logger = logging.getLogger(__name__)


class SymbolNotFoundError(Exception):
    """Raised when a requested instrument symbol is not in the catalog."""


class UpstreamUnavailableError(Exception):
    """Raised when primary/fallback providers or storage fail without stale cache."""


class HistoryUnavailableError(Exception):
    """Raised when persistent 1D history snapshot has not been synced for an instrument."""


@dataclass(frozen=True, slots=True)
class ResolvedQuote:
    provider: str
    upstream_symbol: str
    snapshot: QuoteSnapshot


@dataclass(frozen=True, slots=True)
class _DerivedCacheEntry:
    schema_version: int
    synced_at: datetime
    count: int
    last_time: int
    candles: list[Candle]


class MarketService:
    """Orchestrates live watchlist quotes and GCS/local-backed 1D..3Y candle responses."""

    def __init__(
        self,
        providers: dict[str, MarketDataProvider],
        candle_store: CandleStore | None = None,
        quote_ttl_seconds: int = 30,
        history_cache_ttl_seconds: int = 600,
        history_stale_after_seconds: int = 129600,
        stale_max_age_seconds: int = 86400,
        quote_cache: TtlStaleCache[ResolvedQuote] | None = None,
        daily_cache: TtlStaleCache[DailyHistorySnapshot] | None = None,
    ) -> None:
        self._providers = providers
        self._candle_store: CandleStore = candle_store or NullCandleStore()
        self._quote_ttl_seconds = quote_ttl_seconds
        self._history_cache_ttl_seconds = history_cache_ttl_seconds
        self._history_stale_after_seconds = history_stale_after_seconds
        self._quote_cache = quote_cache or TtlStaleCache[ResolvedQuote](
            stale_max_age_seconds=stale_max_age_seconds
        )
        self._daily_cache = daily_cache or TtlStaleCache[DailyHistorySnapshot](
            stale_max_age_seconds=stale_max_age_seconds
        )
        self._derived_cache: dict[tuple[str, Interval], _DerivedCacheEntry] = {}

    def _provider_chain(self, spec: InstrumentSpec) -> list[tuple[str, str]]:
        chain: list[tuple[str, str]] = [(spec.primary_provider, spec.primary_symbol)]
        if spec.fallback_provider and spec.fallback_symbol:
            chain.append((spec.fallback_provider, spec.fallback_symbol))
        return chain

    async def _load_quote(self, spec: InstrumentSpec) -> ResolvedQuote:
        errors: list[str] = []
        for provider_name, upstream_symbol in self._provider_chain(spec):
            provider = self._providers.get(provider_name)
            if provider is None:
                errors.append(f"{provider_name}: provider not registered")
                continue
            try:
                snapshot = await provider.fetch_quote(upstream_symbol)
                return ResolvedQuote(
                    provider=provider_name,
                    upstream_symbol=upstream_symbol,
                    snapshot=snapshot,
                )
            except ProviderError as exc:
                logger.warning(
                    "Quote fetch failed for %s via %s (%s): %s",
                    spec.symbol,
                    provider_name,
                    upstream_symbol,
                    exc,
                )
                errors.append(f"{provider_name}: {exc}")
        raise ProviderError(f"All providers failed for quote '{spec.symbol}': {'; '.join(errors)}")

    async def _load_daily_snapshot(self, spec: InstrumentSpec) -> DailyHistorySnapshot:
        snapshot = await self._candle_store.load_daily(spec.symbol)
        if snapshot is None or not snapshot.candles:
            raise HistoryUnavailableError(
                f"Daily history snapshot for '{spec.symbol}' is not available yet. "
                "Run the scheduled daily sync job to populate storage."
            )
        return snapshot

    async def _get_instrument_summary(
        self, spec: InstrumentSpec
    ) -> tuple[InstrumentSummary, str | None]:
        result: CacheResult[ResolvedQuote] = await self._quote_cache.get_or_load(
            key=f"quote:{spec.symbol}",
            ttl_seconds=self._quote_ttl_seconds,
            loader=lambda: self._load_quote(spec),
        )
        resolved = result.value
        summary = InstrumentSummary(
            symbol=spec.symbol,
            name=spec.name,
            category=spec.category,
            provider=resolved.provider,
            upstream_symbol=resolved.upstream_symbol,
            decimals=spec.decimals,
            price=resolved.snapshot.price,
            change=resolved.snapshot.change,
            change_percent=resolved.snapshot.change_percent,
            updated_at=result.updated_at,
            stale=result.stale,
        )
        return summary, result.warning

    async def get_markets_summary(self) -> MarketsResponse:
        results = await asyncio.gather(
            *(self._get_instrument_summary(spec) for spec in CORE_INSTRUMENTS),
            return_exceptions=True,
        )

        instruments: list[InstrumentSummary] = []
        warnings: list[str] = []
        any_stale = False

        for spec, outcome in zip(CORE_INSTRUMENTS, results, strict=True):
            if isinstance(outcome, BaseException):
                logger.error("Watchlist summary unavailable for %s: %s", spec.symbol, outcome)
                any_stale = True
                warnings.append(f"{spec.symbol}: {outcome}")
                continue
            summary, item_warning = outcome
            instruments.append(summary)
            if summary.stale:
                any_stale = True
            if item_warning:
                warnings.append(f"{spec.symbol}: {item_warning}")

        if not instruments:
            raise UpstreamUnavailableError(
                "Market data providers are temporarily unavailable for all instruments."
            )

        latest_update = max((item.updated_at for item in instruments), default=datetime.now(UTC))
        return MarketsResponse(
            updated_at=latest_update,
            stale=any_stale,
            warning="; ".join(warnings) if warnings else None,
            instruments=instruments,
        )

    def _get_resampled(
        self,
        spec: InstrumentSpec,
        interval: Interval,
        snapshot: DailyHistorySnapshot,
    ) -> list[Candle]:
        cache_key = (spec.symbol, interval)
        count = len(snapshot.candles)
        last_time = snapshot.candles[-1].time
        cached = self._derived_cache.get(cache_key)
        if (
            cached is not None
            and cached.schema_version == snapshot.schema_version
            and cached.synced_at == snapshot.synced_at
            and cached.count == count
            and cached.last_time == last_time
        ):
            return cached.candles

        base_candles = (
            annotate_daily_candles(snapshot.candles, asset_class=spec.asset_class)
            if snapshot.schema_version < CURRENT_SCHEMA_VERSION
            else snapshot.candles
        )
        candles = resample_daily_candles(base_candles, interval)
        self._derived_cache[cache_key] = _DerivedCacheEntry(
            schema_version=snapshot.schema_version,
            synced_at=snapshot.synced_at,
            count=count,
            last_time=last_time,
            candles=candles,
        )
        return candles

    async def get_candles(self, symbol: str, interval: Interval) -> CandlesResponse:
        spec = get_instrument(symbol)
        if spec is None:
            raise SymbolNotFoundError(f"Unsupported symbol '{symbol}'.")

        try:
            result = await self._daily_cache.get_or_load(
                key=f"daily:{spec.symbol}",
                ttl_seconds=self._history_cache_ttl_seconds,
                loader=lambda: self._load_daily_snapshot(spec),
            )
        except CandleStoreError as exc:
            raise UpstreamUnavailableError(str(exc)) from exc

        snapshot = result.value
        candles = self._get_resampled(spec, interval, snapshot)

        snapshot_age_seconds = max(0.0, (datetime.now(UTC) - snapshot.synced_at).total_seconds())
        snapshot_expired = snapshot_age_seconds > self._history_stale_after_seconds
        stale = result.stale or snapshot_expired

        warning = result.warning
        if warning is None and snapshot_expired:
            age_hours = int(snapshot_age_seconds // 3600)
            warning = (
                f"Daily history snapshot is {age_hours}h old "
                f"(last synced {snapshot.synced_at.isoformat()})."
            )

        return CandlesResponse(
            symbol=spec.symbol,
            name=spec.name,
            category=spec.category,
            interval=interval,
            provider=snapshot.provider,
            upstream_symbol=snapshot.upstream_symbol,
            decimals=spec.decimals,
            stale=stale,
            warning=warning,
            updated_at=snapshot.synced_at,
            candles=candles,
        )
