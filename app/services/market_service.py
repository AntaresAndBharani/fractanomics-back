from __future__ import annotations

import asyncio
import gzip
import hashlib
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from app.cache import CacheResult, TtlStaleCache
from app.instruments import (
    ALL_CURATED_INSTRUMENTS,
    CORE_INSTRUMENTS,
    CatalogGroup,
    InstrumentSpec,
    find_curated_by_upstream,
    get_instrument,
    resolve_bundle_scope,
    validate_dynamic_symbol,
)
from app.models import (
    CURRENT_SCHEMA_VERSION,
    Candle,
    CandleBundleAsset,
    CandleBundleResponse,
    CandlesResponse,
    CatalogInstrument,
    CatalogResponse,
    DailyHistorySnapshot,
    InstrumentSummary,
    Interval,
    MarketSearchResponse,
    MarketsResponse,
    SearchResultItem,
    encode_compact_candle,
)
from app.providers.base import MarketDataProvider, ProviderError, QuoteSnapshot
from app.providers.binance import BinanceProvider
from app.providers.quality import (
    annotate_daily_candles,
    detect_split_adjustment_mismatch,
    detect_tail_continuity_gap,
    prune_unclosed_existing_candles,
)
from app.providers.resample import (
    floor_utc_day,
    merge_daily_candles,
    resample_daily_candles,
)
from app.providers.yahoo import UnsupportedInstrumentError, YahooFinanceProvider
from app.storage import (
    DEFAULT_TAIL_SCAN_MAX_BYTES,
    BundleBlob,
    BundleStore,
    BundleStoreError,
    CandleStore,
    CandleStoreError,
    NullBundleStore,
    NullCandleStore,
)
from app.strategies.norm200 import CandleLike

logger = logging.getLogger(__name__)

_BINANCE_CATALOG_TTL_SECONDS = 21_600  # 6 hours
_BUNDLE_MIN_VALID_RATIO_TO_CACHE = 0.5
# Upper bound on unique valid symbols quoted per GET /api/v1/markets request. Matches the
# largest persisted watchlist (`PortfolioWatchlist.symbols` max_length) so legitimate scoped
# requests are never truncated, while bounding per-request upstream fan-out.
MAX_MARKET_SUMMARY_SYMBOLS = 1000
# Client-facing message for persistent storage failures; internal details are logged only.
_CANDLE_STORE_UNAVAILABLE_MESSAGE = "Persistent candle storage is temporarily unavailable."


class SymbolNotFoundError(Exception):
    """Raised when a requested instrument symbol is invalid or disallowed."""


class BundleScopeNotFoundError(Exception):
    """Raised when a requested market candle bundle scope is invalid or unknown."""


class UpstreamUnavailableError(Exception):
    """Raised when primary/fallback providers or storage fail without stale cache."""


class HistoryUnavailableError(Exception):
    """Raised when persistent 1D history snapshot has not been synced for an instrument."""


def is_bundle_fresh(
    built_at: datetime,
    now_utc: datetime,
    *,
    sync_end_hour_utc: int = 2,
    sync_window_ttl_seconds: int = 1800,
) -> bool:
    """Return True if a stored market bundle is still fresh under the UTC daily sync window."""
    built_utc = (
        built_at.replace(tzinfo=UTC) if built_at.tzinfo is None else built_at.astimezone(UTC)
    )
    now = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    cutoff_today = now.replace(hour=sync_end_hour_utc, minute=0, second=0, microsecond=0)
    if now >= cutoff_today:
        return built_utc >= cutoff_today
    return (now - built_utc).total_seconds() < sync_window_ttl_seconds


def _encode_bundle_gzip(bundle: CandleBundleResponse) -> bytes:
    raw = bundle.model_dump_json().encode("utf-8")
    return gzip.compress(raw, compresslevel=5)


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


def _spec_to_catalog_item(spec: InstrumentSpec, *, curated: bool = True) -> CatalogInstrument:
    return CatalogInstrument(
        symbol=spec.symbol,
        name=spec.name,
        category=spec.category,
        group=spec.group,
        asset_class=spec.asset_class,
        currency=spec.currency,
        decimals=spec.decimals,
        provider=spec.primary_provider,
        upstream_symbol=spec.primary_symbol,
        default_pinned=spec.default_pinned,
        curated=curated,
        indices=list(spec.indices),
        country=spec.country,
        market_cap=spec.market_cap,
    )


def _snapshot_to_spec(symbol: str, snapshot: DailyHistorySnapshot) -> InstrumentSpec | None:
    if snapshot.name is None or snapshot.asset_class is None or snapshot.group is None:
        return None
    if snapshot.provider == "binance":
        return InstrumentSpec(
            symbol=symbol,
            name=snapshot.name,
            category=snapshot.category or "Crypto 24/7",
            decimals=snapshot.decimals if snapshot.decimals is not None else 4,
            primary_provider="binance",
            primary_symbol=snapshot.upstream_symbol,
            fallback_provider="yahoo",
            fallback_symbol=f"{symbol[:-3]}-USD" if symbol.endswith("USD") else None,
            history_provider="binance",
            history_symbol=snapshot.upstream_symbol,
            asset_class=snapshot.asset_class,
            group=snapshot.group,
            currency=snapshot.currency or "USD",
            trading_days_per_week=snapshot.trading_days_per_week or 7,
        )
    return InstrumentSpec(
        symbol=symbol,
        name=snapshot.name,
        category=snapshot.category or "Market",
        decimals=snapshot.decimals if snapshot.decimals is not None else 2,
        primary_provider=snapshot.provider,
        primary_symbol=snapshot.upstream_symbol,
        history_provider=snapshot.provider,
        history_symbol=snapshot.upstream_symbol,
        asset_class=snapshot.asset_class,
        group=snapshot.group,
        currency=snapshot.currency or "USD",
        trading_days_per_week=snapshot.trading_days_per_week or 5,
    )


class MarketService:
    """Orchestrates catalog metadata, scoped live quotes, search, and 1D..3Y candle responses."""

    def __init__(
        self,
        providers: dict[str, MarketDataProvider],
        candle_store: CandleStore | None = None,
        ondemand_candle_store: CandleStore | None = None,
        bundle_store: BundleStore | None = None,
        quote_ttl_seconds: int = 60,
        quote_concurrency: int = 12,
        history_cache_ttl_seconds: int = 600,
        history_stale_after_seconds: int = 129600,
        stale_max_age_seconds: int = 86400,
        daily_cache_max_entries: int = 160,
        derived_cache_max_entries: int = 320,
        quote_cache_max_entries: int = 2048,
        search_cache_ttl_seconds: int = 300,
        ondemand_history_ttl_seconds: int = 86400,
        ondemand_http_timeout_seconds: float = 15.0,
        bundle_build_concurrency: int = 24,
        bundle_part_size: int = 75,
        bundle_sync_window_end_hour_utc: int = 2,
        bundle_sync_window_ttl_seconds: int = 1800,
        bundle_refresh_cooldown_seconds: int = 60,
        utc_clock: Callable[[], datetime] | None = None,
        monotonic_clock: Callable[[], float] | None = None,
        quote_cache: TtlStaleCache[ResolvedQuote] | None = None,
        daily_cache: TtlStaleCache[DailyHistorySnapshot] | None = None,
    ) -> None:
        self._providers = providers
        self._candle_store: CandleStore = candle_store or NullCandleStore()
        self._ondemand_candle_store: CandleStore = ondemand_candle_store or NullCandleStore()
        self._bundle_store: BundleStore = bundle_store or NullBundleStore()
        self._quote_ttl_seconds = quote_ttl_seconds
        self._quote_semaphore = asyncio.Semaphore(max(1, quote_concurrency))
        # Global bound on concurrent cache-miss dynamic symbol resolutions (GCS + upstream
        # Yahoo/Binance calls) so a single request cannot exhaust the shared HTTP pool.
        self._dynamic_resolve_semaphore = asyncio.Semaphore(max(1, quote_concurrency))
        self._history_cache_ttl_seconds = history_cache_ttl_seconds
        self._history_stale_after_seconds = history_stale_after_seconds
        self._derived_cache_max_entries = max(1, derived_cache_max_entries)
        self._search_cache_ttl_seconds = search_cache_ttl_seconds
        self._ondemand_history_ttl_seconds = ondemand_history_ttl_seconds
        self._ondemand_http_timeout_seconds = ondemand_http_timeout_seconds
        self._bundle_build_concurrency = max(1, bundle_build_concurrency)
        self._bundle_part_size = max(1, bundle_part_size)
        self._bundle_sync_window_end_hour_utc = min(23, max(0, bundle_sync_window_end_hour_utc))
        self._bundle_sync_window_ttl_seconds = max(60, bundle_sync_window_ttl_seconds)
        self._bundle_refresh_cooldown_seconds = max(0, bundle_refresh_cooldown_seconds)
        self._utc_clock: Callable[[], datetime] = utc_clock or (lambda: datetime.now(UTC))
        self._monotonic_clock: Callable[[], float] = monotonic_clock or time.monotonic
        self._bundle_locks: dict[str, asyncio.Lock] = {}
        self._bundle_last_forced_rebuild: dict[str, float] = {}
        self._quote_cache = quote_cache or TtlStaleCache[ResolvedQuote](
            stale_max_age_seconds=stale_max_age_seconds,
            max_entries=quote_cache_max_entries,
        )
        self._daily_cache = daily_cache or TtlStaleCache[DailyHistorySnapshot](
            stale_max_age_seconds=stale_max_age_seconds,
            max_entries=daily_cache_max_entries,
        )
        self._dynamic_spec_cache = TtlStaleCache[InstrumentSpec](
            stale_max_age_seconds=stale_max_age_seconds,
            max_entries=256,
        )
        self._search_cache = TtlStaleCache[list[SearchResultItem]](
            stale_max_age_seconds=3600,
            max_entries=128,
        )
        self._binance_pairs_cache = TtlStaleCache[dict[str, str]](
            stale_max_age_seconds=86400,
            max_entries=4,
        )
        self._derived_cache: OrderedDict[tuple[str, Interval], _DerivedCacheEntry] = OrderedDict()

    def get_catalog(
        self,
        *,
        group: CatalogGroup | None = None,
        index: str | None = None,
    ) -> CatalogResponse:
        """Return static curated catalog metadata with zero upstream calls."""
        index_upper = index.strip().upper() if index and index.strip() else None
        items: list[CatalogInstrument] = []
        for spec in ALL_CURATED_INSTRUMENTS:
            if group is not None and spec.group != group:
                continue
            if index_upper is not None and index_upper not in spec.indices:
                continue
            items.append(_spec_to_catalog_item(spec, curated=True))
        return CatalogResponse(count=len(items), instruments=items)

    def _provider_chain(self, spec: InstrumentSpec) -> list[tuple[str, str]]:
        chain: list[tuple[str, str]] = [(spec.primary_provider, spec.primary_symbol)]
        if spec.fallback_provider and spec.fallback_symbol:
            chain.append((spec.fallback_provider, spec.fallback_symbol))
        return chain

    async def _get_binance_usdt_map(self) -> dict[str, str]:
        """Return map of BASE_ASSET -> BINANCE_USDT_SYMBOL from cached exchangeInfo."""
        binance = self._providers.get("binance")
        if not isinstance(binance, BinanceProvider):
            return {}

        async def _load() -> dict[str, str]:
            pairs = await binance.fetch_spot_usdt_pairs()
            return {base: sym for sym, base in pairs}

        try:
            res = await self._binance_pairs_cache.get_or_load(
                key="binance:spot_usdt_map",
                ttl_seconds=_BINANCE_CATALOG_TTL_SECONDS,
                loader=_load,
            )
            return res.value
        except ProviderError as exc:
            logger.warning("Binance spot catalog lookup skipped: %s", exc)
            return {}

    async def _resolve_dynamic_spec(self, clean_symbol: str) -> InstrumentSpec:
        """Resolve a non-curated symbol into an allowed InstrumentSpec."""

        async def _load_spec() -> InstrumentSpec:
            async with self._dynamic_resolve_semaphore:
                return await _load_spec_unbounded()

        async def _load_spec_unbounded() -> InstrumentSpec:
            stored = await self._load_ondemand_stored_safe(clean_symbol)
            if stored is not None:
                rebuilt = _snapshot_to_spec(clean_symbol, stored)
                if rebuilt is not None:
                    return rebuilt

            if clean_symbol.endswith("USD") and len(clean_symbol) > 3:
                base = clean_symbol[:-3]
                usdt_map = await self._get_binance_usdt_map()
                binance_sym = usdt_map.get(base)
                if binance_sym is not None:
                    return InstrumentSpec(
                        symbol=clean_symbol,
                        name=f"{base} Spot",
                        category="Crypto 24/7",
                        decimals=4,
                        primary_provider="binance",
                        primary_symbol=binance_sym,
                        fallback_provider="yahoo",
                        fallback_symbol=f"{base}-USD",
                        history_provider="binance",
                        history_symbol=binance_sym,
                        asset_class="crypto_spot",
                        group="crypto",
                        currency="USD",
                        trading_days_per_week=7,
                        history_tail_provider="yahoo",
                        history_tail_symbol=f"{base}-USD",
                    )

            yahoo = self._providers.get("yahoo")
            if isinstance(yahoo, YahooFinanceProvider):
                meta = await yahoo.resolve_instrument_meta(
                    clean_symbol,
                    timeout_seconds=self._ondemand_http_timeout_seconds,
                )
                return InstrumentSpec(
                    symbol=clean_symbol,
                    name=meta.name,
                    category=meta.category,
                    decimals=meta.decimals,
                    primary_provider="yahoo",
                    primary_symbol=clean_symbol,
                    history_provider="yahoo",
                    history_symbol=clean_symbol,
                    asset_class=meta.asset_class,
                    group=meta.group,
                    currency=meta.currency,
                    trading_days_per_week=7 if meta.asset_class == "crypto_spot" else 5,
                )

            raise SymbolNotFoundError(f"Unsupported symbol '{clean_symbol}'.")

        try:
            res = await self._dynamic_spec_cache.get_or_load(
                key=f"spec:{clean_symbol}",
                ttl_seconds=self._ondemand_history_ttl_seconds,
                loader=_load_spec,
            )
            return res.value
        except UnsupportedInstrumentError as exc:
            raise SymbolNotFoundError(str(exc)) from exc
        except ProviderError as exc:
            raise SymbolNotFoundError(f"Unable to resolve symbol '{clean_symbol}': {exc}") from exc

    async def _load_quote(
        self,
        spec: InstrumentSpec,
        prefetched_binance: dict[str, QuoteSnapshot] | None = None,
    ) -> ResolvedQuote:
        errors: list[str] = []
        for provider_name, upstream_symbol in self._provider_chain(spec):
            if (
                provider_name == "binance"
                and prefetched_binance is not None
                and upstream_symbol in prefetched_binance
            ):
                return ResolvedQuote(
                    provider="binance",
                    upstream_symbol=upstream_symbol,
                    snapshot=prefetched_binance[upstream_symbol],
                )

            provider = self._providers.get(provider_name)
            if provider is None:
                errors.append(f"{provider_name}: provider not registered")
                continue
            try:
                async with self._quote_semaphore:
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

    async def _load_ondemand_stored_safe(self, symbol: str) -> DailyHistorySnapshot | None:
        try:
            return await self._ondemand_candle_store.load_daily(symbol)
        except CandleStoreError as exc:
            logger.warning("On-demand candle read skipped for %s: %s", symbol, exc)
            return None

    async def _fetch_ondemand_history(self, spec: InstrumentSpec) -> list[Candle]:
        primary = self._providers.get(spec.history_provider)
        if primary is None:
            raise ProviderError(f"Provider '{spec.history_provider}' is not registered")

        async def _call_provider(
            prov: MarketDataProvider,
            up_sym: str,
            *,
            full: bool,
        ) -> list[Candle]:
            if isinstance(prov, YahooFinanceProvider | BinanceProvider):
                return await prov.fetch_daily_candles(
                    up_sym,
                    full_history=full,
                    timeout_seconds=self._ondemand_http_timeout_seconds,
                )
            return await prov.fetch_daily_candles(up_sym, full_history=full)

        try:
            return await _call_provider(primary, spec.history_symbol, full=True)
        except ProviderError as primary_exc:
            if spec.fallback_provider and spec.fallback_symbol:
                fb = self._providers.get(spec.fallback_provider)
                if fb is not None:
                    logger.warning(
                        "On-demand primary history failed for %s (%s): %s; trying fallback %s (%s)",
                        spec.symbol,
                        spec.history_symbol,
                        primary_exc,
                        spec.fallback_provider,
                        spec.fallback_symbol,
                    )
                    return await _call_provider(fb, spec.fallback_symbol, full=True)
            raise

    async def _load_or_fetch_ondemand_snapshot(
        self,
        clean_symbol: str,
        *,
        known_spec: InstrumentSpec | None = None,
    ) -> tuple[InstrumentSpec, DailyHistorySnapshot]:
        existing = await self._load_ondemand_stored_safe(clean_symbol)
        now = datetime.now(UTC)
        if (
            existing is not None
            and existing.candles
            and existing.schema_version >= CURRENT_SCHEMA_VERSION
            and (now - existing.synced_at).total_seconds() < self._ondemand_history_ttl_seconds
        ):
            spec = (
                known_spec
                or _snapshot_to_spec(clean_symbol, existing)
                or await self._resolve_dynamic_spec(clean_symbol)
            )
            return spec, existing

        spec = known_spec or await self._resolve_dynamic_spec(clean_symbol)
        fetched: list[Candle] | None = None
        if (
            existing is not None
            and existing.candles
            and existing.schema_version >= CURRENT_SCHEMA_VERSION
            and existing.upstream_symbol == spec.history_symbol
        ):
            primary = self._providers.get(spec.history_provider)
            if primary is not None:
                try:
                    if isinstance(primary, YahooFinanceProvider | BinanceProvider):
                        inc = await primary.fetch_daily_candles(
                            spec.history_symbol,
                            full_history=False,
                            timeout_seconds=self._ondemand_http_timeout_seconds,
                        )
                    else:
                        inc = await primary.fetch_daily_candles(
                            spec.history_symbol,
                            full_history=False,
                        )
                    has_gap, _ = detect_tail_continuity_gap(
                        existing.candles,
                        inc,
                        trading_days_per_week=spec.trading_days_per_week,
                    )
                    has_split = detect_split_adjustment_mismatch(existing.candles, inc)
                    if not has_gap and not has_split:
                        cleaned = prune_unclosed_existing_candles(
                            existing.candles,
                            inc,
                            today_utc_epoch=floor_utc_day(int(now.timestamp())),
                            trading_days_per_week=spec.trading_days_per_week,
                        )
                        fetched = merge_daily_candles(cleaned, inc)
                except ProviderError:
                    fetched = None

        if fetched is None:
            try:
                fetched = await self._fetch_ondemand_history(spec)
            except ProviderError as exc:
                if existing is not None and existing.candles:
                    return spec, existing
                raise UpstreamUnavailableError(
                    f"Unable to fetch on-demand 1D history for '{clean_symbol}': {exc}"
                ) from exc

        if not fetched:
            if existing is not None and existing.candles:
                return spec, existing
            raise HistoryUnavailableError(
                f"Upstream providers returned 0 daily candles for '{clean_symbol}'."
            )

        annotated = annotate_daily_candles(fetched, asset_class=spec.asset_class)
        snapshot = DailyHistorySnapshot(
            schema_version=CURRENT_SCHEMA_VERSION,
            symbol=spec.symbol,
            provider=spec.history_provider,
            upstream_symbol=spec.history_symbol,
            synced_at=now,
            candles=annotated,
            name=spec.name,
            category=spec.category,
            currency=spec.currency,
            asset_class=spec.asset_class,
            group=spec.group,
            decimals=spec.decimals,
            trading_days_per_week=spec.trading_days_per_week,
        )
        try:
            await self._ondemand_candle_store.save_daily(snapshot)
        except CandleStoreError as exc:
            logger.warning("On-demand GCS cache write skipped for %s: %s", spec.symbol, exc)
        return spec, snapshot

    async def _get_instrument_summary(
        self,
        spec: InstrumentSpec,
        prefetched_binance: dict[str, QuoteSnapshot] | None = None,
    ) -> tuple[InstrumentSummary, str | None]:
        result: CacheResult[ResolvedQuote] = await self._quote_cache.get_or_load(
            key=f"quote:{spec.symbol}",
            ttl_seconds=self._quote_ttl_seconds,
            loader=lambda: self._load_quote(spec, prefetched_binance=prefetched_binance),
        )
        resolved = result.value
        currency = resolved.snapshot.currency or spec.currency
        summary = InstrumentSummary(
            symbol=spec.symbol,
            name=spec.name,
            category=spec.category,
            provider=resolved.provider,
            upstream_symbol=resolved.upstream_symbol,
            decimals=spec.decimals,
            currency=currency,
            group=spec.group,
            asset_class=spec.asset_class,
            default_pinned=spec.default_pinned,
            price=resolved.snapshot.price,
            change=resolved.snapshot.change,
            change_percent=resolved.snapshot.change_percent,
            updated_at=result.updated_at,
            stale=result.stale,
        )
        return summary, result.warning

    async def get_markets_summary(
        self,
        symbols: Sequence[str] | None = None,
    ) -> MarketsResponse:
        target_specs: list[InstrumentSpec] = []
        if symbols is None:
            target_specs = list(CORE_INSTRUMENTS)
        else:
            seen: set[str] = set()
            dynamic_candidates: list[str] = []
            for raw in symbols:
                try:
                    clean = validate_dynamic_symbol(raw)
                except ValueError:
                    continue
                if clean in seen:
                    continue
                if len(seen) >= MAX_MARKET_SUMMARY_SYMBOLS:
                    logger.warning(
                        "Market summary request truncated to %d unique symbols",
                        MAX_MARKET_SUMMARY_SYMBOLS,
                    )
                    break
                seen.add(clean)
                curated = get_instrument(clean)
                if curated is not None:
                    target_specs.append(curated)
                else:
                    dynamic_candidates.append(clean)

            if dynamic_candidates:
                resolved_dyn = await asyncio.gather(
                    *(self._resolve_dynamic_spec(sym) for sym in dynamic_candidates),
                    return_exceptions=True,
                )
                for item in resolved_dyn:
                    if isinstance(item, InstrumentSpec):
                        target_specs.append(item)

        if not target_specs:
            raise UpstreamUnavailableError("No valid instruments requested for market quotes.")

        prefetched_binance: dict[str, QuoteSnapshot] = {}
        binance = self._providers.get("binance")
        binance_syms = [
            spec.primary_symbol for spec in target_specs if spec.primary_provider == "binance"
        ]
        if isinstance(binance, BinanceProvider) and len(binance_syms) > 1:
            try:
                prefetched_binance = await binance.fetch_quotes_batch(binance_syms)
            except ProviderError as exc:
                logger.warning("Binance batch 24hr quote request failed: %s", exc)

        results = await asyncio.gather(
            *(
                self._get_instrument_summary(spec, prefetched_binance=prefetched_binance)
                for spec in target_specs
            ),
            return_exceptions=True,
        )

        instruments: list[InstrumentSummary] = []
        warnings: list[str] = []
        any_stale = False

        for spec, outcome in zip(target_specs, results, strict=True):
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
            self._derived_cache.move_to_end(cache_key)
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
        self._derived_cache.move_to_end(cache_key)
        while len(self._derived_cache) > self._derived_cache_max_entries:
            self._derived_cache.popitem(last=False)
        return candles

    async def get_candles(self, symbol: str, interval: Interval) -> CandlesResponse:
        try:
            clean_symbol = validate_dynamic_symbol(symbol)
        except ValueError as exc:
            raise SymbolNotFoundError(str(exc)) from exc

        curated_spec = get_instrument(clean_symbol)
        if curated_spec is not None:
            spec = curated_spec
            if spec.asset_class == "equity":

                async def _load_curated_stock() -> DailyHistorySnapshot:
                    stored = await self._candle_store.load_daily(spec.symbol)
                    if stored is not None and stored.candles:
                        return stored
                    _, fallback_snap = await self._load_or_fetch_ondemand_snapshot(
                        spec.symbol,
                        known_spec=spec,
                    )
                    return fallback_snap

                try:
                    result = await self._daily_cache.get_or_load(
                        key=f"daily:{spec.symbol}",
                        ttl_seconds=self._history_cache_ttl_seconds,
                        loader=_load_curated_stock,
                    )
                except CandleStoreError as exc:
                    logger.warning("Candle store read failed for '%s': %s", spec.symbol, exc)
                    raise UpstreamUnavailableError(_CANDLE_STORE_UNAVAILABLE_MESSAGE) from exc
            else:
                try:
                    result = await self._daily_cache.get_or_load(
                        key=f"daily:{spec.symbol}",
                        ttl_seconds=self._history_cache_ttl_seconds,
                        loader=lambda: self._load_daily_snapshot(spec),
                    )
                except CandleStoreError as exc:
                    logger.warning("Candle store read failed for '%s': %s", spec.symbol, exc)
                    raise UpstreamUnavailableError(_CANDLE_STORE_UNAVAILABLE_MESSAGE) from exc
            snapshot = result.value
        else:
            spec_box: list[InstrumentSpec] = []

            async def _load_ondemand() -> DailyHistorySnapshot:
                resolved_spec, snap = await self._load_or_fetch_ondemand_snapshot(clean_symbol)
                spec_box.append(resolved_spec)
                return snap

            result = await self._daily_cache.get_or_load(
                key=f"ondemand:{clean_symbol}",
                ttl_seconds=self._history_cache_ttl_seconds,
                loader=_load_ondemand,
            )
            snapshot = result.value
            if spec_box:
                spec = spec_box[0]
            else:
                rebuilt = _snapshot_to_spec(clean_symbol, snapshot)
                spec = rebuilt or await self._resolve_dynamic_spec(clean_symbol)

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
            currency=spec.currency,
            stale=stale,
            warning=warning,
            updated_at=snapshot.synced_at,
            candles=candles,
        )

    async def search_markets(self, query: str, *, limit: int = 15) -> MarketSearchResponse:
        """Search curated assets plus live Yahoo Finance & Binance SPOT USDT symbols."""
        cleaned = query.strip()
        bounded_limit = max(1, min(limit, 30))
        if not cleaned:
            return MarketSearchResponse(query="", results=[])

        upper_q = cleaned.upper()
        curated_ranked: list[tuple[int, SearchResultItem]] = []
        seen_symbols: set[str] = set()

        for spec in ALL_CURATED_INSTRUMENTS:
            sym_up = spec.symbol.upper()
            up_up = spec.primary_symbol.upper()
            name_up = spec.name.upper()
            indices_text = " ".join(spec.indices)
            country_text = spec.country or ""
            haystack = (
                f"{sym_up} {up_up} {name_up} {spec.category} {spec.currency} "
                f"{indices_text} {country_text}"
            ).upper()
            if upper_q in haystack:
                if sym_up == upper_q or up_up == upper_q:
                    rank = 0
                elif sym_up.startswith(upper_q) or up_up.startswith(upper_q):
                    rank = 1
                elif upper_q in sym_up or upper_q in up_up:
                    rank = 2
                elif name_up.startswith(upper_q):
                    rank = 3
                else:
                    rank = 4
                curated_ranked.append(
                    (
                        rank,
                        SearchResultItem(
                            symbol=spec.symbol,
                            name=spec.name,
                            category=spec.category,
                            group=spec.group,
                            asset_class=spec.asset_class,
                            currency=spec.currency,
                            decimals=spec.decimals,
                            provider=spec.primary_provider,
                            upstream_symbol=spec.primary_symbol,
                            curated=True,
                            indices=list(spec.indices),
                        ),
                    )
                )
                seen_symbols.add(spec.symbol)

        curated_ranked.sort(key=lambda pair: pair[0])
        curated_hits = [item for _, item in curated_ranked]

        if len(cleaned) < 2:
            return MarketSearchResponse(query=cleaned, results=curated_hits[:bounded_limit])

        async def _load_live_hits() -> list[SearchResultItem]:
            yahoo_hits: list[SearchResultItem] = []
            binance_hits: list[SearchResultItem] = []

            yahoo = self._providers.get("yahoo")
            binance_map_task = self._get_binance_usdt_map()
            yahoo_task = (
                yahoo.search_instruments(cleaned, limit=bounded_limit)
                if isinstance(yahoo, YahooFinanceProvider)
                else asyncio.sleep(0, result=[])
            )
            usdt_map, raw_yahoo = await asyncio.gather(
                binance_map_task, yahoo_task, return_exceptions=True
            )

            if isinstance(raw_yahoo, list):
                for hit in raw_yahoo:
                    curated_match = find_curated_by_upstream(hit.symbol)
                    if curated_match is not None:
                        continue
                    group_map: dict[str, tuple[CatalogGroup, str]] = {
                        "INDEX": ("indices", "Equity Index"),
                        "FUTURE": ("commodities", "Commodity Futures"),
                        "CRYPTOCURRENCY": ("crypto", "Crypto 24/7"),
                        "ETF": ("etfs", "ETF"),
                        "EQUITY": ("stocks", "Stock"),
                    }
                    asset_map = {
                        "INDEX": "equity_index",
                        "FUTURE": "continuous_futures",
                        "CRYPTOCURRENCY": "crypto_spot",
                        "ETF": "etf",
                        "EQUITY": "equity",
                    }
                    grp, cat = group_map.get(hit.quote_type, ("etfs", "ETF"))
                    ac = asset_map.get(hit.quote_type, "etf")
                    if hit.quote_type == "ETF" and any(
                        kw in f"{hit.name} {hit.symbol}".lower()
                        for kw in ("bitcoin", "ethereum", "solana", "xrp", "crypto", "btc")
                    ):
                        grp = "crypto_etfs"
                        cat = "Crypto ETF"
                    yahoo_hits.append(
                        SearchResultItem(
                            symbol=hit.symbol,
                            name=hit.name,
                            category=cat,
                            group=grp,
                            asset_class=ac,  # type: ignore[arg-type]
                            currency="USD",
                            decimals=2,
                            provider="yahoo",
                            upstream_symbol=hit.symbol,
                            exchange=hit.exchange,
                            curated=False,
                        )
                    )

            if isinstance(usdt_map, dict):
                for base, b_sym in usdt_map.items():
                    if upper_q not in base and upper_q not in b_sym:
                        continue
                    canonical = f"{base}USD"
                    if get_instrument(canonical) is not None:
                        continue
                    binance_hits.append(
                        SearchResultItem(
                            symbol=canonical,
                            name=f"{base} Spot",
                            category="Crypto 24/7",
                            group="crypto",
                            asset_class="crypto_spot",
                            currency="USD",
                            decimals=4,
                            provider="binance",
                            upstream_symbol=b_sym,
                            exchange="Binance",
                            curated=False,
                        )
                    )
                    if len(binance_hits) >= bounded_limit:
                        break

            return yahoo_hits + binance_hits

        cache_res = await self._search_cache.get_or_load(
            key=f"search:{upper_q}:{bounded_limit}",
            ttl_seconds=self._search_cache_ttl_seconds,
            loader=_load_live_hits,
        )

        combined = list(curated_hits)
        for item in cache_res.value:
            if item.symbol in seen_symbols:
                continue
            seen_symbols.add(item.symbol)
            combined.append(item)
            if len(combined) >= bounded_limit:
                break

        return MarketSearchResponse(query=cleaned, results=combined[:bounded_limit])

    async def _load_bundle_safe(self, scope: str) -> BundleBlob | None:
        try:
            return await self._bundle_store.load_bundle(scope)
        except BundleStoreError as exc:
            logger.warning("Bundle store read failed for '%s': %s", scope, exc)
            return None

    async def _save_bundle_safe(
        self,
        scope: str,
        payload_gz: bytes,
        built_at: datetime,
    ) -> BundleBlob | None:
        try:
            return await self._bundle_store.save_bundle(scope, payload_gz, built_at)
        except BundleStoreError as exc:
            logger.warning("Bundle store write skipped for '%s': %s", scope, exc)
            return None

    async def _load_snapshot_for_bundle(
        self,
        spec: InstrumentSpec,
    ) -> DailyHistorySnapshot | None:
        try:
            stored = await self._candle_store.load_daily(spec.symbol)
            if stored is not None and stored.candles:
                return stored
        except CandleStoreError as exc:
            logger.warning("Bundle snapshot read failed for '%s': %s", spec.symbol, exc)
        if spec.asset_class == "equity":
            try:
                ondemand = await self._ondemand_candle_store.load_daily(spec.symbol)
                if ondemand is not None and ondemand.candles:
                    return ondemand
            except CandleStoreError as exc:
                logger.warning(
                    "Bundle on-demand fallback read failed for '%s': %s", spec.symbol, exc
                )
        return None

    async def load_daily_snapshot_for_strategy(
        self,
        symbol: str,
    ) -> tuple[str, DailyHistorySnapshot | None]:
        """Load persisted 1D snapshot without polluting _daily_cache (bounded 1Gi RAM).

        Returns (currency_code, snapshot). Makes zero upstream HTTP calls.
        """
        spec = get_instrument(symbol)
        if spec is not None:
            snap = await self._load_snapshot_for_bundle(spec)
            currency = (snap.currency if snap and snap.currency else spec.currency) or "USD"
            return currency.strip().upper() or "USD", snap
        try:
            ondemand = await self._ondemand_candle_store.load_daily(symbol)
            if ondemand is not None and ondemand.candles:
                currency = (ondemand.currency or "USD").strip().upper() or "USD"
                return currency, ondemand
        except CandleStoreError as exc:
            logger.warning("Horizon on-demand read failed for '%s': %s", symbol, exc)
        return "USD", None

    async def load_daily_fast_candles_for_strategy(
        self,
        symbol: str,
    ) -> tuple[str, Sequence[CandleLike] | None]:
        """Load full-history 1D OHLC bars via fast decoding without tail byte truncation."""
        return await self.load_daily_tail_for_strategy(symbol, max_tail_bytes=0)

    async def load_daily_tail_for_strategy(
        self,
        symbol: str,
        *,
        max_tail_bytes: int = DEFAULT_TAIL_SCAN_MAX_BYTES,
    ) -> tuple[str, Sequence[CandleLike] | None]:
        """Load recent 1D OHLC bars via fast tail decoding without polluting _daily_cache.

        Falls back to ``load_daily`` for stores that do not implement ``load_daily_tail``.
        Returns ``(currency_code, candles_or_none)``. Makes zero upstream HTTP calls.
        """

        async def _read_store(
            store: CandleStore,
        ) -> tuple[str | None, Sequence[CandleLike]] | None:
            loader = getattr(store, "load_daily_tail", None)
            if callable(loader):
                res: tuple[str | None, Sequence[CandleLike]] | None = await loader(
                    symbol, max_tail_bytes=max_tail_bytes
                )
                return res
            snap = await store.load_daily(symbol)
            if snap is None or not snap.candles:
                return None
            return snap.currency, snap.candles

        spec = get_instrument(symbol)
        if spec is not None:
            try:
                stored = await _read_store(self._candle_store)
                if stored is not None and stored[1]:
                    ccy = stored[0] or spec.currency or "USD"
                    return ccy.strip().upper() or "USD", stored[1]
            except CandleStoreError as exc:
                logger.warning("Tail snapshot read failed for '%s': %s", spec.symbol, exc)
            if spec.asset_class == "equity":
                try:
                    ondemand = await _read_store(self._ondemand_candle_store)
                    if ondemand is not None and ondemand[1]:
                        ccy = ondemand[0] or spec.currency or "USD"
                        return ccy.strip().upper() or "USD", ondemand[1]
                except CandleStoreError as exc:
                    logger.warning(
                        "Tail on-demand fallback read failed for '%s': %s", spec.symbol, exc
                    )
            return (spec.currency or "USD").strip().upper() or "USD", None

        try:
            ondemand = await _read_store(self._ondemand_candle_store)
            if ondemand is not None and ondemand[1]:
                return (ondemand[0] or "USD").strip().upper() or "USD", ondemand[1]
        except CandleStoreError as exc:
            logger.warning("Tail on-demand read failed for '%s': %s", symbol, exc)
        return "USD", None

    async def get_candles_bundle(
        self,
        scope: str,
        *,
        part: int = 0,
        force_refresh: bool = False,
    ) -> BundleBlob:
        """Return a pre-gzipped 1D market bundle (or bounded part) from persisted snapshots."""
        try:
            canonical_scope, all_specs = resolve_bundle_scope(scope)
        except ValueError as exc:
            raise BundleScopeNotFoundError(str(exc)) from exc

        total_scope_symbols = len(all_specs)
        total_parts = max(
            1, (total_scope_symbols + self._bundle_part_size - 1) // self._bundle_part_size
        )
        if part < 0 or part >= total_parts:
            raise BundleScopeNotFoundError(
                f"Invalid bundle part {part} for scope '{canonical_scope}' "
                f"(valid range: 0..{total_parts - 1})."
            )

        start = part * self._bundle_part_size
        specs = all_specs[start : start + self._bundle_part_size]
        storage_key = (
            canonical_scope if total_parts == 1 else f"{canonical_scope}__p{part}of{total_parts}"
        )

        lock = self._bundle_locks.setdefault(storage_key, asyncio.Lock())
        async with lock:
            now_utc = self._utc_clock()
            if now_utc.tzinfo is None:
                now_utc = now_utc.replace(tzinfo=UTC)
            else:
                now_utc = now_utc.astimezone(UTC)

            existing = await self._load_bundle_safe(storage_key)
            if existing is not None:
                fresh = is_bundle_fresh(
                    existing.updated_at,
                    now_utc,
                    sync_end_hour_utc=self._bundle_sync_window_end_hour_utc,
                    sync_window_ttl_seconds=self._bundle_sync_window_ttl_seconds,
                )
                if not force_refresh and fresh:
                    return existing
                if force_refresh and self._bundle_refresh_cooldown_seconds > 0:
                    last_forced = self._bundle_last_forced_rebuild.get(storage_key)
                    now_mono = self._monotonic_clock()
                    if (
                        last_forced is not None
                        and (now_mono - last_forced) < self._bundle_refresh_cooldown_seconds
                    ):
                        return existing

            sem = asyncio.Semaphore(self._bundle_build_concurrency)

            async def _fetch_one(
                spec: InstrumentSpec,
            ) -> tuple[InstrumentSpec, CandleBundleAsset | None]:
                # Convert each snapshot to its compact asset while still holding a semaphore
                # slot so full `Candle` object graphs are released early (bounded peak RAM).
                async with sem:
                    snapshot = await self._load_snapshot_for_bundle(spec)
                    if snapshot is None or not snapshot.candles:
                        return spec, None
                    base_candles = (
                        annotate_daily_candles(snapshot.candles, asset_class=spec.asset_class)
                        if snapshot.schema_version < CURRENT_SCHEMA_VERSION
                        else snapshot.candles
                    )
                    # `model_construct` skips re-validating (and copying) the compact tuples.
                    asset = CandleBundleAsset.model_construct(
                        name=spec.name,
                        category=spec.category,
                        provider=snapshot.provider,
                        upstream_symbol=snapshot.upstream_symbol,
                        decimals=spec.decimals,
                        currency=spec.currency,
                        updated_at=snapshot.synced_at,
                        c=[encode_compact_candle(bar) for bar in base_candles],
                    )
                    return spec, asset

            results = await asyncio.gather(*(_fetch_one(spec) for spec in specs))

            assets: dict[str, CandleBundleAsset] = {}
            missing_symbols: list[str] = []
            for spec, asset in results:
                if asset is None:
                    missing_symbols.append(spec.symbol)
                    continue
                assets[spec.symbol] = asset

            if specs and not assets:
                if existing is not None:
                    logger.warning(
                        "All snapshot reads missed for bundle '%s'; serving prior cached bundle",
                        storage_key,
                    )
                    return existing
                raise HistoryUnavailableError(
                    f"No persisted 1D snapshots are available for bundle scope "
                    f"'{canonical_scope}' (part {part})."
                )

            bundle = CandleBundleResponse(
                scope=canonical_scope,
                trading_day_utc=now_utc.strftime("%Y-%m-%d"),
                built_at=now_utc,
                symbol_count=len(assets),
                part=part,
                total_parts=total_parts,
                total_scope_symbols=total_scope_symbols,
                missing_symbols=missing_symbols,
                assets=assets,
            )
            payload_gz = await asyncio.to_thread(_encode_bundle_gzip, bundle)

            if force_refresh:
                self._bundle_last_forced_rebuild[storage_key] = self._monotonic_clock()

            valid_ratio = (len(assets) / len(specs)) if specs else 1.0
            if valid_ratio >= _BUNDLE_MIN_VALID_RATIO_TO_CACHE:
                saved = await self._save_bundle_safe(storage_key, payload_gz, now_utc)
                if saved is not None:
                    return saved
            else:
                logger.warning(
                    "Skipping persistent write for degraded bundle '%s' (%d/%d assets present)",
                    storage_key,
                    len(assets),
                    len(specs),
                )

            digest = hashlib.sha256(payload_gz).hexdigest()[:16]
            return BundleBlob(payload_gz=payload_gz, etag=f'"{digest}"', updated_at=now_utc)
