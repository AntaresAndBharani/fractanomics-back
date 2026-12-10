from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from app.cache import CacheResult, TtlStaleCache
from app.instruments import CORE_INSTRUMENTS, InstrumentSpec, get_instrument
from app.models import (
    Candle,
    CandlesResponse,
    InstrumentSummary,
    Interval,
    MarketsResponse,
)
from app.providers.base import MarketDataProvider, ProviderError, QuoteSnapshot

logger = logging.getLogger(__name__)

_CANDLE_TTL_SECONDS: dict[Interval, int] = {
    "15m": 45,
    "1H": 120,
    "4H": 120,
    "1D": 300,
    "1W": 600,
}


class SymbolNotFoundError(Exception):
    """Raised when a requested instrument symbol is not in the catalog."""


class UpstreamUnavailableError(Exception):
    """Raised when primary/fallback providers and stale cache cannot satisfy a request."""


@dataclass(frozen=True, slots=True)
class ResolvedQuote:
    provider: str
    upstream_symbol: str
    snapshot: QuoteSnapshot


@dataclass(frozen=True, slots=True)
class ResolvedCandles:
    provider: str
    upstream_symbol: str
    candles: list[Candle]


class MarketService:
    """Orchestrates market data resolution, caching, and fallback across providers."""

    def __init__(
        self,
        providers: dict[str, MarketDataProvider],
        quote_ttl_seconds: int = 30,
        stale_max_age_seconds: int = 86400,
        quote_cache: TtlStaleCache[ResolvedQuote] | None = None,
        candle_cache: TtlStaleCache[ResolvedCandles] | None = None,
    ) -> None:
        self._providers = providers
        self._quote_ttl_seconds = quote_ttl_seconds
        self._quote_cache = quote_cache or TtlStaleCache[ResolvedQuote](
            stale_max_age_seconds=stale_max_age_seconds
        )
        self._candle_cache = candle_cache or TtlStaleCache[ResolvedCandles](
            stale_max_age_seconds=stale_max_age_seconds
        )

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

    async def _load_candles(self, spec: InstrumentSpec, interval: Interval) -> ResolvedCandles:
        errors: list[str] = []
        for provider_name, upstream_symbol in self._provider_chain(spec):
            provider = self._providers.get(provider_name)
            if provider is None:
                errors.append(f"{provider_name}: provider not registered")
                continue
            try:
                candles = await provider.fetch_candles(upstream_symbol, interval)
                return ResolvedCandles(
                    provider=provider_name,
                    upstream_symbol=upstream_symbol,
                    candles=candles,
                )
            except ProviderError as exc:
                logger.warning(
                    "Candle fetch failed for %s [%s] via %s (%s): %s",
                    spec.symbol,
                    interval,
                    provider_name,
                    upstream_symbol,
                    exc,
                )
                errors.append(f"{provider_name}: {exc}")
        raise ProviderError(
            f"All providers failed for candles '{spec.symbol}' [{interval}]: {'; '.join(errors)}"
        )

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

    async def get_candles(self, symbol: str, interval: Interval) -> CandlesResponse:
        spec = get_instrument(symbol)
        if spec is None:
            raise SymbolNotFoundError(f"Unsupported symbol '{symbol}'.")

        ttl = _CANDLE_TTL_SECONDS[interval]
        try:
            result = await self._candle_cache.get_or_load(
                key=f"candles:{spec.symbol}:{interval}",
                ttl_seconds=ttl,
                loader=lambda: self._load_candles(spec, interval),
            )
        except ProviderError as exc:
            raise UpstreamUnavailableError(str(exc)) from exc

        resolved = result.value
        return CandlesResponse(
            symbol=spec.symbol,
            name=spec.name,
            category=spec.category,
            interval=interval,
            provider=resolved.provider,
            upstream_symbol=resolved.upstream_symbol,
            decimals=spec.decimals,
            stale=result.stale,
            warning=result.warning,
            updated_at=result.updated_at,
            candles=resolved.candles,
        )
