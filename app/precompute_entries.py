from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Sequence

import httpx

from app.config import Settings
from app.services.market_service import MarketService
from app.services.recent_entries_service import (
    PrecomputeRecentEntriesResult,
    RecentEntriesService,
)
from app.storage import (
    GcsTokenProvider,
    NullCandleStore,
    NullHorizonStore,
    build_candle_store,
    build_ondemand_candle_store,
    build_recent_entries_store,
)
from app.strategies.registry import STRATEGY_IDS

logger = logging.getLogger(__name__)


async def precompute_entries(
    *,
    settings: Settings | None = None,
    strategy_ids: Sequence[str] | None = None,
    allow_partial: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> PrecomputeRecentEntriesResult:
    """Scan curated 1D history snapshots and persist the precomputed recent-entries snapshot."""
    cfg = settings or Settings()
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(cfg.sync_http_timeout_seconds),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=64),
        follow_redirects=True,
    )

    try:
        token_provider = GcsTokenProvider(client=client, access_token=cfg.gcs_access_token)
        candle_store = build_candle_store(cfg, client, token_provider=token_provider)
        if isinstance(candle_store, NullCandleStore):
            raise RuntimeError(
                "No persistent 1D candle store configured "
                "(set HISTORY_GCS_BUCKET or HISTORY_LOCAL_DIR)."
            )
        ondemand_store = build_ondemand_candle_store(cfg, client, token_provider=token_provider)
        recent_entries_store = build_recent_entries_store(
            cfg, client, token_provider=token_provider
        )
        if isinstance(recent_entries_store, NullHorizonStore):
            raise RuntimeError(
                "No persistent recent-entries store configured "
                "(set HISTORY_GCS_BUCKET or HISTORY_LOCAL_DIR)."
            )

        market_service = MarketService(
            providers={},
            candle_store=candle_store,
            ondemand_candle_store=ondemand_store,
        )
        service = RecentEntriesService(
            market_service=market_service,
            store=recent_entries_store,
            concurrency=cfg.recent_entries_concurrency,
            cache_max_entries=cfg.recent_entries_cache_max_entries,
            refresh_cooldown_seconds=cfg.recent_entries_refresh_cooldown_seconds,
            sync_window_end_hour_utc=cfg.bundle_sync_window_end_hour_utc,
            sync_window_ttl_seconds=cfg.bundle_sync_window_ttl_seconds,
            latest_ram_ttl_seconds=cfg.recent_entries_latest_ram_ttl_seconds,
            max_snapshot_age_days=cfg.recent_entries_max_snapshot_age_days,
        )
        return await service.precompute_curated_entries(
            strategy_ids=strategy_ids,
            allow_partial=allow_partial,
        )
    finally:
        if owns_client:
            await client.aclose()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m app.precompute_entries",
        description="Precompute curated Recent Entries snapshot into GCS or local disk.",
    )
    parser.add_argument(
        "--strategy",
        action="append",
        dest="strategy_ids",
        choices=STRATEGY_IDS,
        help="Strategy id to precompute (repeatable; defaults to all registered strategies).",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Persist snapshot even if fewer than 50%% of curated assets have stored history.",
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
        result = asyncio.run(
            precompute_entries(
                settings=cfg,
                strategy_ids=args.strategy_ids,
                allow_partial=args.allow_partial,
            )
        )
    except Exception as exc:
        logger.error("Recent entries precompute failed: %s", exc)
        return 1

    logger.info(
        "Precomputed recent entries snapshot: as_of=%s scanned=%d/%d missing=%d "
        "entries=%d signals=%d duration_ms=%d",
        result.as_of_date,
        result.scanned_count,
        result.total_universe_count,
        result.missing_data_count,
        result.entries_count,
        result.signals_count,
        result.duration_ms,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
