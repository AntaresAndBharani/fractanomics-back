from __future__ import annotations

import argparse
import asyncio
import logging
import os
import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import httpx

from app.config import Settings
from app.instruments import (
    ALL_CURATED_INSTRUMENTS,
    CORE_5_SYMBOLS,
    CORE_INSTRUMENTS,
    CURATED_STOCK_INSTRUMENTS,
    InstrumentSpec,
    get_index_constituents,
    get_instrument,
)
from app.models import CURRENT_SCHEMA_VERSION, Candle, DailyHistorySnapshot
from app.providers.base import MarketDataProvider, ProviderError
from app.providers.binance import BinanceProvider
from app.providers.quality import (
    annotate_daily_candles,
    detect_split_adjustment_mismatch,
    detect_tail_continuity_gap,
    prune_unclosed_existing_candles,
)
from app.providers.resample import (
    epoch_to_utc_date,
    floor_utc_day,
    merge_daily_candles,
)
from app.providers.yahoo import YahooFinanceProvider
from app.storage import CandleStore, CandleStoreError, NullCandleStore, build_candle_store

SyncScope = Literal["core", "stocks", "all"]
logger = logging.getLogger(__name__)

_DAY_SECONDS = 86_400
_COARSE_SNAPSHOT_MIN_BARS = 50
_COARSE_SNAPSHOT_MAX_AVG_STEP_SECONDS = 7 * _DAY_SECONDS
_NON_CORE_FAILURE_RATIO_LIMIT = 0.20


def _is_coarse_daily_snapshot(candles: Sequence[Candle]) -> bool:
    """Detect degraded monthly/quarterly snapshots stored instead of true 1D bars."""
    if len(candles) < _COARSE_SNAPSHOT_MIN_BARS:
        return False
    span_seconds = candles[-1].time - candles[0].time
    avg_step = span_seconds / (len(candles) - 1)
    return avg_step > _COARSE_SNAPSHOT_MAX_AVG_STEP_SECONDS


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Outcome summary for a single asset daily history sync."""

    symbol: str
    provider: str
    upstream_symbol: str
    mode: str
    candle_count: int
    first_date: str
    last_date: str


async def _fetch_primary_or_fallback(
    spec: InstrumentSpec,
    providers: dict[str, MarketDataProvider],
    *,
    full_history: bool,
) -> tuple[list[Candle], str, str]:
    primary_provider = providers.get(spec.history_provider)
    if primary_provider is None:
        raise ProviderError(f"Primary history provider '{spec.history_provider}' is not registered")

    try:
        fetched = await primary_provider.fetch_daily_candles(
            spec.history_symbol,
            full_history=full_history,
        )
        return fetched, spec.history_provider, spec.history_symbol
    except ProviderError as primary_exc:
        if spec.history_tail_provider and spec.history_tail_symbol:
            fallback_provider = providers.get(spec.history_tail_provider)
            if fallback_provider is None:
                raise primary_exc
            logger.warning(
                "Primary history feed failed for %s (%s): %s; trying fallback %s (%s)",
                spec.symbol,
                spec.history_symbol,
                primary_exc,
                spec.history_tail_provider,
                spec.history_tail_symbol,
            )
            fetched = await fallback_provider.fetch_daily_candles(
                spec.history_tail_symbol,
                full_history=full_history,
            )
            return fetched, spec.history_tail_provider, spec.history_tail_symbol
        raise


async def sync_instrument(
    spec: InstrumentSpec,
    providers: dict[str, MarketDataProvider],
    store: CandleStore,
    *,
    force_full: bool = False,
) -> SyncResult:
    """Sync canonical 1D history for one instrument into `store`."""
    existing: DailyHistorySnapshot | None = None
    if not force_full:
        existing = await store.load_daily(spec.symbol)

    need_full = (
        force_full
        or existing is None
        or len(existing.candles) == 0
        or existing.schema_version < CURRENT_SCHEMA_VERSION
        or existing.upstream_symbol != spec.history_symbol
        or _is_coarse_daily_snapshot(existing.candles)
    )
    mode = "full" if need_full else "incremental"

    fetched, resolved_provider, resolved_upstream = await _fetch_primary_or_fallback(
        spec,
        providers,
        full_history=need_full,
    )

    if not need_full and existing is not None:
        has_gap, gap_days = detect_tail_continuity_gap(
            existing.candles,
            fetched,
            trading_days_per_week=spec.trading_days_per_week,
        )
        has_split = detect_split_adjustment_mismatch(existing.candles, fetched)
        if has_gap or has_split:
            reason = (
                f"{gap_days}-day tail continuity gap"
                if has_gap
                else "retroactive split/adjustment divergence"
            )
            logger.warning(
                "Detected %s for %s; escalating incremental sync to full backfill",
                reason,
                spec.symbol,
            )
            need_full = True
            mode = "full"
            fetched, resolved_provider, resolved_upstream = await _fetch_primary_or_fallback(
                spec,
                providers,
                full_history=True,
            )

    now = datetime.now(UTC)
    today_utc_epoch = floor_utc_day(int(now.timestamp()))

    if existing is not None and (not need_full or resolved_provider != spec.history_provider):
        cleaned_existing = prune_unclosed_existing_candles(
            existing.candles,
            fetched,
            today_utc_epoch=today_utc_epoch,
            trading_days_per_week=spec.trading_days_per_week,
        )
        merged = merge_daily_candles(cleaned_existing, fetched)
    else:
        merged = fetched

    if (
        spec.history_tail_provider
        and spec.history_tail_symbol
        and resolved_provider != spec.history_tail_provider
    ):
        tail_provider = providers.get(spec.history_tail_provider)
        if tail_provider is not None:
            try:
                tail_candles = await tail_provider.fetch_daily_candles(
                    spec.history_tail_symbol,
                    full_history=False,
                )
                if tail_candles:
                    merged = merge_daily_candles(merged, tail_candles)
                    resolved_provider = f"{resolved_provider}+{spec.history_tail_provider}"
            except ProviderError as tail_exc:
                logger.warning(
                    "Optional daily tail sync failed for %s via %s (%s): %s; keeping %s series",
                    spec.symbol,
                    spec.history_tail_provider,
                    spec.history_tail_symbol,
                    tail_exc,
                    resolved_provider,
                )

    if not merged:
        raise ProviderError(f"Upstream providers returned 0 daily candles for '{spec.symbol}'")

    annotated = annotate_daily_candles(merged, asset_class=spec.asset_class)

    snapshot = DailyHistorySnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        symbol=spec.symbol,
        provider=resolved_provider,
        upstream_symbol=resolved_upstream,
        synced_at=now,
        candles=annotated,
    )
    await store.save_daily(snapshot)

    first_date = epoch_to_utc_date(annotated[0].time).isoformat()
    last_date = epoch_to_utc_date(annotated[-1].time).isoformat()
    return SyncResult(
        symbol=spec.symbol,
        provider=resolved_provider,
        upstream_symbol=resolved_upstream,
        mode=mode,
        candle_count=len(annotated),
        first_date=first_date,
        last_date=last_date,
    )


async def _sync_with_retry(
    spec: InstrumentSpec,
    providers: dict[str, MarketDataProvider],
    store: CandleStore,
    *,
    force_full: bool,
    semaphore: asyncio.Semaphore,
    retry_delay_seconds: float,
    max_retries: int = 1,
    request_delay_seconds: float = 0.0,
) -> SyncResult:
    async with semaphore:
        if request_delay_seconds > 0:
            jitter = random.uniform(0.0, min(0.25, request_delay_seconds))
            await asyncio.sleep(request_delay_seconds + jitter)

        total_attempts = max(1, max_retries + 1)
        last_exc: Exception | None = None
        for attempt in range(total_attempts):
            try:
                return await sync_instrument(
                    spec,
                    providers=providers,
                    store=store,
                    force_full=force_full,
                )
            except (ProviderError, CandleStoreError) as exc:
                last_exc = exc
                if attempt + 1 >= total_attempts:
                    raise
                delay = retry_delay_seconds * (2**attempt)
                if delay > 0:
                    delay += random.uniform(0.0, min(0.5, delay * 0.25))
                logger.warning(
                    "Sync attempt %d/%d failed for %s (%s); retrying after %.1fs",
                    attempt + 1,
                    total_attempts,
                    spec.symbol,
                    exc,
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc


def _resolve_target_specs(
    *,
    scope: SyncScope,
    symbols: Sequence[str] | None,
    indices: Sequence[str] | None,
) -> list[InstrumentSpec]:
    if symbols:
        specs: list[InstrumentSpec] = []
        for raw in symbols:
            spec = get_instrument(raw)
            if spec is None:
                raise ValueError(f"Unsupported instrument symbol '{raw}'.")
            specs.append(spec)
        return specs

    if indices:
        seen: set[str] = set()
        specs = []
        for raw_idx in indices:
            idx_specs = get_index_constituents(raw_idx)
            if not idx_specs:
                raise ValueError(f"No curated constituents found for index '{raw_idx}'.")
            for spec in idx_specs:
                if spec.symbol not in seen:
                    seen.add(spec.symbol)
                    specs.append(spec)
        return specs

    if scope == "stocks":
        return list(CURATED_STOCK_INSTRUMENTS)
    if scope == "all":
        return list(ALL_CURATED_INSTRUMENTS)
    return list(CORE_INSTRUMENTS)


def _read_env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for environment variable '{name}': {raw!r}") from exc


async def sync_all_instruments(
    *,
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
    candle_store: CandleStore | None = None,
    symbols: Sequence[str] | None = None,
    indices: Sequence[str] | None = None,
    scope: SyncScope = "core",
    shard_index: int = 0,
    shard_count: int = 1,
    force_full: bool = False,
    retry_delay_seconds: float | None = None,
    max_retries: int | None = None,
    request_delay_seconds: float | None = None,
) -> tuple[list[SyncResult], list[str]]:
    """Sync daily history across selected instruments with optional modulo sharding & pacing."""
    if shard_count < 1:
        raise ValueError(f"shard_count must be >= 1, got {shard_count}.")
    if shard_index < 0 or shard_index >= shard_count:
        raise ValueError(
            f"shard_index must satisfy 0 <= shard_index < {shard_count}, got {shard_index}."
        )

    cfg = settings or Settings()
    effective_retry_delay = (
        cfg.sync_retry_base_delay_seconds if retry_delay_seconds is None else retry_delay_seconds
    )
    effective_max_retries = cfg.sync_max_retries if max_retries is None else max_retries
    effective_req_delay = (
        cfg.sync_request_delay_seconds if request_delay_seconds is None else request_delay_seconds
    )

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(cfg.sync_http_timeout_seconds),
        follow_redirects=True,
    )

    try:
        store = candle_store or build_candle_store(cfg, client)
        if isinstance(store, NullCandleStore):
            raise CandleStoreError(
                "No persistent 1D store configured (set HISTORY_GCS_BUCKET or HISTORY_LOCAL_DIR)."
            )

        providers: dict[str, MarketDataProvider] = {
            "yahoo": YahooFinanceProvider(client=client, base_urls=cfg.yahoo_base_urls),
            "binance": BinanceProvider(client=client, base_urls=cfg.effective_binance_base_urls),
        }

        all_specs = _resolve_target_specs(scope=scope, symbols=symbols, indices=indices)
        specs = (
            [spec for idx, spec in enumerate(all_specs) if idx % shard_count == shard_index]
            if shard_count > 1
            else all_specs
        )
        if shard_count > 1:
            logger.info(
                "Sync shard %d/%d selected %d of %d instrument(s) (scope=%s)",
                shard_index,
                shard_count,
                len(specs),
                len(all_specs),
                scope,
            )
        if not specs:
            return [], []

        semaphore = asyncio.Semaphore(max(1, cfg.sync_concurrency))

        async def _run_one(spec: InstrumentSpec) -> SyncResult | str:
            try:
                res = await _sync_with_retry(
                    spec,
                    providers=providers,
                    store=store,
                    force_full=force_full,
                    semaphore=semaphore,
                    retry_delay_seconds=effective_retry_delay,
                    max_retries=effective_max_retries,
                    request_delay_seconds=effective_req_delay,
                )
                logger.info(
                    "Synced %s (%s via %s/%s): %d 1D candles [%s .. %s]",
                    res.symbol,
                    res.mode,
                    res.provider,
                    res.upstream_symbol,
                    res.candle_count,
                    res.first_date,
                    res.last_date,
                )
                return res
            except (ProviderError, CandleStoreError) as exc:
                msg = f"{spec.symbol}: {exc}"
                logger.error("Daily sync failed for %s", msg)
                return msg

        outcomes = await asyncio.gather(*(_run_one(spec) for spec in specs))

        results: list[SyncResult] = []
        errors: list[str] = []
        for outcome in outcomes:
            if isinstance(outcome, SyncResult):
                results.append(outcome)
            else:
                errors.append(outcome)
        return results, errors
    finally:
        if owns_client:
            await client.aclose()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.sync",
        description="Sync full 1D market history snapshots into GCS or local disk.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Force full inception 1D backfill even if an existing snapshot is present.",
    )
    parser.add_argument(
        "--scope",
        choices=("core", "stocks", "all"),
        default="core",
        help="Instrument universe to sync when --symbol/--index are omitted (default: core).",
    )
    parser.add_argument(
        "--index",
        action="append",
        dest="indices",
        help="Sync all curated constituents of the given index (e.g. IBEX35); repeatable.",
    )
    parser.add_argument(
        "--symbol",
        action="append",
        dest="symbols",
        help="Sync only specific symbol(s); repeatable.",
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        default=None,
        help="Zero-based shard index (defaults to CLOUD_RUN_TASK_INDEX or 0).",
    )
    parser.add_argument(
        "--shard-count",
        type=int,
        default=None,
        help="Total shard count (defaults to CLOUD_RUN_TASK_COUNT or 1).",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    cfg = Settings()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    try:
        shard_index = (
            args.shard_index
            if args.shard_index is not None
            else _read_env_int("CLOUD_RUN_TASK_INDEX", 0)
        )
        shard_count = (
            args.shard_count
            if args.shard_count is not None
            else _read_env_int("CLOUD_RUN_TASK_COUNT", 1)
        )
        results, errors = asyncio.run(
            sync_all_instruments(
                settings=cfg,
                symbols=args.symbols,
                indices=args.indices,
                scope=args.scope,
                shard_index=shard_index,
                shard_count=shard_count,
                force_full=bool(args.full),
            )
        )
    except (CandleStoreError, ValueError) as exc:
        logger.error("Daily history sync aborted: %s", exc)
        return 1

    total = len(results) + len(errors)
    logger.info(
        "Daily history sync completed: %d succeeded, %d failed (scope=%s, shard=%d/%d)",
        len(results),
        len(errors),
        args.scope,
        shard_index,
        shard_count,
    )

    if total == 0 or not errors:
        return 0

    if args.symbols:
        return 1

    failed_symbols = {err.split(":", 1)[0].strip() for err in errors}
    core_failed = sorted(failed_symbols & set(CORE_5_SYMBOLS))
    failure_ratio = len(errors) / total
    if core_failed or not results or failure_ratio > _NON_CORE_FAILURE_RATIO_LIMIT:
        logger.error(
            "Daily sync exceeded failure policy (core_failed=%s, failure_ratio=%.2f)",
            core_failed,
            failure_ratio,
        )
        return 1

    logger.warning(
        "Completed full sync with %d isolated non-core ticker warning(s): %s",
        len(errors),
        "; ".join(errors),
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
