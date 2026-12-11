from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from app.config import Settings
from app.instruments import CORE_INSTRUMENTS, InstrumentSpec, get_instrument
from app.models import Candle, DailyHistorySnapshot
from app.providers.base import MarketDataProvider, ProviderError
from app.providers.binance import BinanceProvider
from app.providers.resample import epoch_to_utc_date, merge_daily_candles
from app.providers.yahoo import YahooFinanceProvider
from app.storage import CandleStore, CandleStoreError, NullCandleStore, build_candle_store

logger = logging.getLogger(__name__)

_DAY_SECONDS = 86_400
_COARSE_SNAPSHOT_MIN_BARS = 50
_COARSE_SNAPSHOT_MAX_AVG_STEP_SECONDS = 7 * _DAY_SECONDS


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
        or existing.upstream_symbol != spec.history_symbol
        or _is_coarse_daily_snapshot(existing.candles)
    )
    mode = "full" if need_full else "incremental"

    primary_provider = providers.get(spec.history_provider)
    if primary_provider is None:
        raise ProviderError(f"Primary history provider '{spec.history_provider}' is not registered")

    resolved_provider = spec.history_provider
    resolved_upstream = spec.history_symbol
    fetched: list[Candle]

    try:
        fetched = await primary_provider.fetch_daily_candles(
            spec.history_symbol,
            full_history=need_full,
        )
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
                full_history=need_full,
            )
            resolved_provider = spec.history_tail_provider
            resolved_upstream = spec.history_tail_symbol
        else:
            raise

    merged = (
        merge_daily_candles(existing.candles, fetched)
        if existing is not None and (not need_full or resolved_provider != spec.history_provider)
        else fetched
    )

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

    now = datetime.now(UTC)
    snapshot = DailyHistorySnapshot(
        symbol=spec.symbol,
        provider=resolved_provider,
        upstream_symbol=resolved_upstream,
        synced_at=now,
        candles=merged,
    )
    await store.save_daily(snapshot)

    first_date = epoch_to_utc_date(merged[0].time).isoformat()
    last_date = epoch_to_utc_date(merged[-1].time).isoformat()
    return SyncResult(
        symbol=spec.symbol,
        provider=resolved_provider,
        upstream_symbol=resolved_upstream,
        mode=mode,
        candle_count=len(merged),
        first_date=first_date,
        last_date=last_date,
    )


async def sync_all_instruments(
    *,
    settings: Settings | None = None,
    http_client: httpx.AsyncClient | None = None,
    candle_store: CandleStore | None = None,
    symbols: Sequence[str] | None = None,
    force_full: bool = False,
) -> tuple[list[SyncResult], list[str]]:
    """Sync daily history sequentially across configured core instruments."""
    cfg = settings or Settings()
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
            "binance": BinanceProvider(client=client, base_url=cfg.binance_base_url),
        }

        specs: list[InstrumentSpec] = []
        if symbols:
            for raw in symbols:
                spec = get_instrument(raw)
                if spec is None:
                    raise ValueError(f"Unsupported instrument symbol '{raw}'.")
                specs.append(spec)
        else:
            specs = list(CORE_INSTRUMENTS)

        results: list[SyncResult] = []
        errors: list[str] = []
        for spec in specs:
            try:
                res = await sync_instrument(
                    spec,
                    providers=providers,
                    store=store,
                    force_full=force_full,
                )
                results.append(res)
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
            except (ProviderError, CandleStoreError) as exc:
                msg = f"{spec.symbol}: {exc}"
                errors.append(msg)
                logger.error("Daily sync failed for %s", msg)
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
        "--symbol",
        action="append",
        dest="symbols",
        help="Sync only specific symbol(s); repeatable (default: all CORE_INSTRUMENTS).",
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
        results, errors = asyncio.run(
            sync_all_instruments(
                settings=cfg,
                symbols=args.symbols,
                force_full=bool(args.full),
            )
        )
    except (CandleStoreError, ValueError) as exc:
        logger.error("Daily history sync aborted: %s", exc)
        return 1

    logger.info(
        "Daily history sync completed: %d succeeded, %d failed",
        len(results),
        len(errors),
    )
    return 1 if errors else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
