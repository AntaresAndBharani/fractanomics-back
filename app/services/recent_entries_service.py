from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.instruments import ALL_CURATED_INSTRUMENTS, InstrumentSpec, get_instrument
from app.models import (
    RECENT_ENTRY_WINDOW_ORDER,
    RecentEntriesCountsResponse,
    RecentEntriesPayloadResponse,
    RecentEntriesStreamRequest,
    RecentEntryItemResponse,
    RecentEntryWindow,
    StrategyDescriptorResponse,
)
from app.services.market_service import MarketService, is_bundle_fresh
from app.storage.horizon_store import HorizonStore, NullHorizonStore
from app.strategies.ha_ma import extract_recent_entries_ha_ma
from app.strategies.norm200 import (
    DAY_SECONDS,
    extract_recent_entries_norm200,
    floor_utc_day,
)
from app.strategies.registry import STRATEGY_IDS, get_all_strategies
from app.strategies.types import RecentEntryRecord

logger = logging.getLogger(__name__)

_CACHE_SCHEMA_VERSION = 2
_MIN_VALID_RATIO_TO_CACHE = 0.5
_PROGRESS_EVERY = 60
_FUTURE_CLOCK_SKEW_SECONDS = 3600

_EXTRACTORS: dict[str, Callable[[Sequence[Any], int, str], list[RecentEntryRecord]]] = {
    "norm200_1s": lambda candles, now_epoch, as_of: extract_recent_entries_norm200(
        candles, as_of_date=as_of, now_epoch_seconds=now_epoch
    ),
    "ha_ma_1m": lambda candles, now_epoch, as_of: extract_recent_entries_ha_ma(
        candles, as_of_date=as_of, now_epoch_seconds=now_epoch
    ),
}


@dataclass(frozen=True, slots=True)
class PrecomputeRecentEntriesResult:
    """Summary returned by the batch precompute job."""

    as_of_date: str
    built_at: datetime
    scanned_count: int
    missing_data_count: int
    total_universe_count: int
    entries_count: int
    signals_count: int
    duration_ms: int


@dataclass(frozen=True, slots=True)
class RecentEntriesSnapshotResult:
    """Fast-path snapshot payload paired with ETag and build metadata."""

    payload: dict[str, Any]
    etag: str
    built_at: datetime
    from_ram: bool


def classify_entry_windows(entry_kind: str, age_calendar_days: int) -> list[RecentEntryWindow]:
    """Map an entry to the cumulative recency windows it belongs to."""
    if entry_kind == "signal" or age_calendar_days <= 0:
        return list(RECENT_ENTRY_WINDOW_ORDER)
    if age_calendar_days <= 3:
        return ["3d", "1w", "2w"]
    if age_calendar_days <= 7:
        return ["1w", "2w"]
    if age_calendar_days <= 14:
        return ["2w"]
    return []


def _format_ndjson_line(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


def _sort_key(item: dict[str, Any]) -> tuple[int, int, str, str]:
    return (
        0 if item["entry_kind"] == "signal" else 1,
        int(item["age_calendar_days"]),
        str(item["symbol"]),
        str(item["strategy_id"]),
    )


def _build_item(
    symbol: str, spec: InstrumentSpec | None, currency: str, rec: RecentEntryRecord
) -> dict[str, Any] | None:
    windows = classify_entry_windows(rec.entry_kind, rec.age_calendar_days)
    if not windows:
        return None
    item = RecentEntryItemResponse(
        symbol=symbol,
        name=spec.name if spec is not None else symbol,
        group=spec.group if spec is not None else None,
        category=spec.category if spec is not None else None,
        indices=list(spec.indices) if spec is not None else [],
        currency=currency or "USD",
        decimals=spec.decimals if spec is not None else 2,
        market_cap=spec.market_cap if spec is not None else None,
        curated=spec is not None,
        strategy_id=rec.strategy_id,
        entry_kind=rec.entry_kind,  # type: ignore[arg-type]
        signal_date=rec.signal_date,
        entry_date=rec.entry_date,
        entry_price=rec.entry_price,
        current_price=rec.current_price,
        return_since_entry_pct=rec.return_since_entry_pct,
        trade_status=rec.trade_status,  # type: ignore[arg-type]
        exit_date=rec.exit_date,
        exit_price=rec.exit_price,
        z_score=rec.z_score,
        norm_value=rec.norm_value,
        last_closed_date=rec.last_closed_date,
        age_calendar_days=rec.age_calendar_days,
        windows=windows,
        earliest_window=windows[0],
    )
    return item.model_dump()


def _compute_counts(entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    by_window: dict[str, int] = {w: 0 for w in RECENT_ENTRY_WINDOW_ORDER}
    by_strategy = {sid: 0 for sid in STRATEGY_IDS}
    for e in entries:
        for w in e["windows"]:
            by_window[w] += 1
        by_strategy[e["strategy_id"]] = by_strategy.get(e["strategy_id"], 0) + 1
    return RecentEntriesCountsResponse(
        by_window=dict(by_window),
        by_strategy=by_strategy,
        total_entries=len(entries),
        unique_assets=len({e["symbol"] for e in entries}),
    ).model_dump()


class RecentEntriesService:
    """Scans the curated universe for recent strategy entries and pending signals."""

    def __init__(
        self,
        market_service: MarketService,
        store: HorizonStore | None = None,
        *,
        concurrency: int = 24,
        cache_max_entries: int = 16,
        refresh_cooldown_seconds: int = 60,
        sync_window_end_hour_utc: int = 2,
        sync_window_ttl_seconds: int = 1800,
        latest_ram_ttl_seconds: int = 300,
        max_snapshot_age_days: int = 7,
        extra_symbol_cache_ttl_seconds: int = 600,
        extra_symbol_cache_max_entries: int = 256,
        utc_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._market_service = market_service
        self._store: HorizonStore = store or NullHorizonStore()
        self._concurrency = max(1, min(concurrency, 64))
        self._cache_max_entries = max(2, cache_max_entries)
        self._refresh_cooldown = max(0, refresh_cooldown_seconds)
        self._sync_end_hour = sync_window_end_hour_utc
        self._sync_ttl = sync_window_ttl_seconds
        self._latest_ram_ttl = max(0, latest_ram_ttl_seconds)
        self._max_snapshot_age_seconds = max(1, max_snapshot_age_days) * DAY_SECONDS
        self._extra_cache_ttl = max(0, extra_symbol_cache_ttl_seconds)
        self._extra_cache_max_entries = max(8, extra_symbol_cache_max_entries)
        self._utc_clock = utc_clock or (lambda: datetime.now(UTC))
        self._ram_cache: OrderedDict[str, tuple[datetime, dict[str, Any]]] = OrderedDict()
        self._ram_latest: OrderedDict[str, tuple[float, datetime, dict[str, Any]]] = OrderedDict()
        self._extra_ram: OrderedDict[
            tuple[str, str, tuple[str, ...]], tuple[float, bool, list[dict[str, Any]]]
        ] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_refresh: dict[str, float] = {}

    # ---- cache helpers -------------------------------------------------
    @staticmethod
    def _cache_key(strategy_ids: Sequence[str], as_of_date: str) -> str:
        material = json.dumps(
            {"v": _CACHE_SCHEMA_VERSION, "s": sorted(strategy_ids), "as_of": as_of_date},
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @staticmethod
    def _latest_cache_key(strategy_ids: Sequence[str]) -> str:
        material = json.dumps(
            {"v": _CACHE_SCHEMA_VERSION, "s": sorted(strategy_ids), "kind": "latest"},
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _fresh(self, built_at: datetime, now_utc: datetime) -> bool:
        return is_bundle_fresh(
            built_at,
            now_utc,
            sync_end_hour_utc=self._sync_end_hour,
            sync_window_ttl_seconds=self._sync_ttl,
        )

    def _get_ram(self, key: str, now_utc: datetime) -> dict[str, Any] | None:
        hit = self._ram_cache.get(key)
        if hit is None:
            return None
        built_at, payload = hit
        if not self._fresh(built_at, now_utc):
            self._ram_cache.pop(key, None)
            return None
        self._ram_cache.move_to_end(key)
        return payload

    def _set_ram(self, key: str, built_at: datetime, payload: dict[str, Any]) -> None:
        self._ram_cache[key] = (built_at, payload)
        self._ram_cache.move_to_end(key)
        while len(self._ram_cache) > self._cache_max_entries:
            self._ram_cache.popitem(last=False)

    async def _load_persistent(self, key: str, now_utc: datetime) -> dict[str, Any] | None:
        try:
            blob = await self._store.load_cache(key)
        except Exception as exc:  # best-effort cache
            logger.warning("Recent-entries store read failed for '%s': %s", key[:12], exc)
            return None
        if blob is None or not self._fresh(blob.updated_at, now_utc):
            return None
        data = blob.payload
        if data.get("schema_version") != _CACHE_SCHEMA_VERSION:
            return None
        payload = data.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
            return None
        self._set_ram(key, blob.updated_at, payload)
        return payload

    def _is_latest_usable(self, built_at: datetime, now_utc: datetime) -> bool:
        built = (
            built_at.replace(tzinfo=UTC) if built_at.tzinfo is None else built_at.astimezone(UTC)
        )
        now = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
        age = (now - built).total_seconds()
        return -_FUTURE_CLOCK_SKEW_SECONDS <= age <= self._max_snapshot_age_seconds

    def _get_ram_latest(self, latest_key: str) -> tuple[datetime, dict[str, Any]] | None:
        if self._latest_ram_ttl <= 0:
            return None
        hit = self._ram_latest.get(latest_key)
        if hit is None:
            return None
        loaded_at, built_at, payload = hit
        if (time.monotonic() - loaded_at) >= self._latest_ram_ttl:
            self._ram_latest.pop(latest_key, None)
            return None
        self._ram_latest.move_to_end(latest_key)
        return built_at, payload

    def _set_ram_latest(self, latest_key: str, built_at: datetime, payload: dict[str, Any]) -> None:
        self._ram_latest[latest_key] = (time.monotonic(), built_at, payload)
        self._ram_latest.move_to_end(latest_key)
        while len(self._ram_latest) > self._cache_max_entries:
            self._ram_latest.popitem(last=False)

    async def _load_persistent_unchecked(
        self, key: str, *, now_utc: datetime
    ) -> tuple[datetime, dict[str, Any]] | None:
        try:
            blob = await self._store.load_cache(key)
        except Exception as exc:  # best-effort cache
            logger.warning("Recent-entries store read failed for '%s': %s", key[:12], exc)
            return None
        if blob is None or not self._is_latest_usable(blob.updated_at, now_utc):
            return None
        data = blob.payload
        if data.get("schema_version") != _CACHE_SCHEMA_VERSION:
            return None
        payload = data.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
            return None
        built_at = blob.updated_at
        built_at_raw = payload.get("built_at")
        if isinstance(built_at_raw, str):
            try:
                parsed = datetime.fromisoformat(built_at_raw)
                built_at = (
                    parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
                )
            except ValueError:
                built_at = blob.updated_at
        if not self._is_latest_usable(built_at, now_utc):
            return None
        return built_at, payload

    async def _save_persistent_pair(
        self,
        dated_key: str,
        latest_key: str,
        built_at: datetime,
        payload: dict[str, Any],
        *,
        raise_on_error: bool = False,
    ) -> None:
        envelope = {"schema_version": _CACHE_SCHEMA_VERSION, "payload": payload}
        for key in (dated_key, latest_key):
            try:
                await self._store.save_cache(key, envelope, built_at)
            except Exception as exc:
                if raise_on_error:
                    raise
                logger.warning("Recent-entries store write skipped for '%s': %s", key[:12], exc)

    @staticmethod
    def _compute_etag(
        payload: dict[str, Any], strategy_ids: Sequence[str], extras: Sequence[str]
    ) -> str:
        material = json.dumps(
            {
                "v": _CACHE_SCHEMA_VERSION,
                "as_of": payload.get("as_of_date"),
                "built_at": payload.get("built_at"),
                "s": sorted(strategy_ids),
                "x": sorted(extras),
                "scanned": payload.get("scanned_count"),
                "missing": payload.get("missing_data_count"),
                "counts": payload.get("counts"),
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        return f'"{hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]}"'

    # ---- scanning -----------------------------------------------------
    async def _scan(
        self,
        symbols: Sequence[str],
        strategy_ids: Sequence[str],
        now_epoch: int,
        as_of_date: str,
    ) -> AsyncIterator[tuple[str, str | None, list[RecentEntryRecord] | None]]:
        sem = asyncio.Semaphore(self._concurrency)

        def _extract(candles: list[Any]) -> list[RecentEntryRecord]:
            out: list[RecentEntryRecord] = []
            for sid in strategy_ids:
                out.extend(_EXTRACTORS[sid](candles, now_epoch, as_of_date))
            return out

        needs_full_history = "ha_ma_1m" in strategy_ids
        full_fast_loader = getattr(
            self._market_service, "load_daily_fast_candles_for_strategy", None
        )
        tail_loader = getattr(self._market_service, "load_daily_tail_for_strategy", None)

        async def _one(sym: str) -> tuple[str, str | None, list[RecentEntryRecord] | None]:
            async with sem:
                try:
                    candles: Sequence[Any] | None
                    if needs_full_history and callable(full_fast_loader):
                        ccy, candles = await full_fast_loader(sym)
                    elif callable(tail_loader):
                        ccy, candles = await tail_loader(sym)
                    else:
                        ccy, snap = await self._market_service.load_daily_snapshot_for_strategy(sym)
                        candles = snap.candles if snap is not None else None
                    if not candles:
                        return sym, None, None
                    records = await asyncio.to_thread(_extract, candles)
                except Exception as exc:  # one bad symbol must not abort the stream
                    logger.warning("Recent-entries scan skipped for '%s': %s", sym, exc)
                    return sym, None, None
                return sym, ccy, records

        tasks = [asyncio.create_task(_one(s)) for s in symbols]
        try:
            for coro in asyncio.as_completed(tasks):
                yield await coro
        finally:
            pending = [t for t in tasks if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    @staticmethod
    def _items_for(
        sym: str, ccy: str, records: Sequence[RecentEntryRecord]
    ) -> list[dict[str, Any]]:
        spec = get_instrument(sym)
        items: list[dict[str, Any]] = []
        for rec in records:
            item = _build_item(sym, spec, ccy, rec)
            if item is not None:
                items.append(item)
        return items

    def _assemble(
        self,
        *,
        as_of_date: str,
        built_at: datetime,
        cached: bool,
        scanned: int,
        missing: int,
        total_universe: int,
        strategy_ids: Sequence[str],
        entries: list[dict[str, Any]],
    ) -> dict[str, Any]:
        entries.sort(key=_sort_key)
        descriptors = [
            StrategyDescriptorResponse(
                strategy_id=d.strategy_id, name=d.name, short_name=d.short_name
            ).model_dump()
            for d in get_all_strategies()
            if d.strategy_id in strategy_ids
        ]
        return RecentEntriesPayloadResponse(
            as_of_date=as_of_date,
            built_at=built_at.isoformat(),
            cached=cached,
            scanned_count=scanned,
            missing_data_count=missing,
            total_universe_count=total_universe,
            strategies=descriptors,  # type: ignore[arg-type]
            counts=_compute_counts(entries),  # type: ignore[arg-type]
            entries=entries,  # type: ignore[arg-type]
        ).model_dump()

    async def _scan_extras(
        self,
        extras: Sequence[str],
        strategy_ids: Sequence[str],
        now_epoch: int,
        as_of_date: str,
        *,
        bypass_cache: bool = False,
    ) -> tuple[int, int, list[dict[str, Any]]]:
        sorted_sids = tuple(sorted(strategy_ids))
        now_mono = time.monotonic()
        to_scan: list[str] = []
        scanned = 0
        missing = 0
        items: list[dict[str, Any]] = []

        for sym in extras:
            cache_key = (sym, as_of_date, sorted_sids)
            if not bypass_cache and self._extra_cache_ttl > 0:
                hit = self._extra_ram.get(cache_key)
                if hit is not None and (now_mono - hit[0]) < self._extra_cache_ttl:
                    self._extra_ram.move_to_end(cache_key)
                    if hit[1]:
                        scanned += 1
                        items.extend(hit[2])
                    else:
                        missing += 1
                    continue
                if hit is not None:
                    self._extra_ram.pop(cache_key, None)
            to_scan.append(sym)

        if to_scan:
            write_mono = time.monotonic()
            async for sym, ccy, records in self._scan(to_scan, strategy_ids, now_epoch, as_of_date):
                cache_key = (sym, as_of_date, sorted_sids)
                if ccy is None or records is None:
                    missing += 1
                    self._extra_ram[cache_key] = (write_mono, False, [])
                else:
                    sym_items = self._items_for(sym, ccy, records)
                    scanned += 1
                    items.extend(sym_items)
                    self._extra_ram[cache_key] = (write_mono, True, sym_items)
                self._extra_ram.move_to_end(cache_key)
                while len(self._extra_ram) > self._extra_cache_max_entries:
                    self._extra_ram.popitem(last=False)

        return scanned, missing, items

    async def precompute_curated_entries(
        self,
        *,
        strategy_ids: Sequence[str] | None = None,
        allow_partial: bool = False,
    ) -> PrecomputeRecentEntriesResult:
        """Scan the full curated universe and persist both dated and latest snapshots."""
        started = time.monotonic()
        now_utc = self._utc_clock()
        now_utc = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
        now_epoch = floor_utc_day(int(now_utc.timestamp())) + DAY_SECONDS - 1
        as_of_date = (now_utc - timedelta(days=1)).date().isoformat()
        sids = list(strategy_ids) if strategy_ids else list(STRATEGY_IDS)
        dated_key = self._cache_key(sids, as_of_date)
        latest_key = self._latest_cache_key(sids)
        universe = [spec.symbol for spec in ALL_CURATED_INSTRUMENTS]
        total = len(universe)

        scanned = 0
        missing = 0
        entries: list[dict[str, Any]] = []
        async for sym, ccy, records in self._scan(universe, sids, now_epoch, as_of_date):
            if ccy is None or records is None:
                missing += 1
            else:
                scanned += 1
                entries.extend(self._items_for(sym, ccy, records))

        if not allow_partial and (total == 0 or (scanned / total) < _MIN_VALID_RATIO_TO_CACHE):
            raise RuntimeError(
                f"Insufficient valid assets scanned ({scanned}/{total}) to persist "
                "recent entries snapshot."
            )

        payload = self._assemble(
            as_of_date=as_of_date,
            built_at=now_utc,
            cached=False,
            scanned=scanned,
            missing=missing,
            total_universe=total,
            strategy_ids=sids,
            entries=entries,
        )
        await self._save_persistent_pair(
            dated_key, latest_key, now_utc, payload, raise_on_error=True
        )
        self._set_ram(dated_key, now_utc, payload)
        self._set_ram_latest(latest_key, now_utc, payload)
        signals_count = sum(1 for item in entries if item.get("entry_kind") == "signal")
        return PrecomputeRecentEntriesResult(
            as_of_date=as_of_date,
            built_at=now_utc,
            scanned_count=scanned,
            missing_data_count=missing,
            total_universe_count=total,
            entries_count=len(entries),
            signals_count=signals_count,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    async def get_snapshot(
        self,
        *,
        strategy_ids: Sequence[str] | None = None,
        extra_symbols: Sequence[str] = (),
        refresh: bool = False,
    ) -> RecentEntriesSnapshotResult | None:
        """Return the latest precomputed snapshot without scanning the curated universe."""
        now_utc = self._utc_clock()
        now_utc = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
        as_of_date = (now_utc - timedelta(days=1)).date().isoformat()
        sids = list(strategy_ids) if strategy_ids else list(STRATEGY_IDS)
        dated_key = self._cache_key(sids, as_of_date)
        latest_key = self._latest_cache_key(sids)

        base: dict[str, Any] | None = None
        built_at = now_utc
        from_ram = False

        if not refresh:
            ram_hit = self._get_ram_latest(latest_key)
            if ram_hit is not None and self._is_latest_usable(ram_hit[0], now_utc):
                built_at, base = ram_hit
                from_ram = True

        if base is None:
            lock = self._locks.setdefault(latest_key, asyncio.Lock())
            async with lock:
                if not refresh:
                    ram_hit = self._get_ram_latest(latest_key)
                    if ram_hit is not None and self._is_latest_usable(ram_hit[0], now_utc):
                        built_at, base = ram_hit
                        from_ram = True
                if base is None:
                    loaded = await self._load_persistent_unchecked(latest_key, now_utc=now_utc)
                    if loaded is None:
                        loaded = await self._load_persistent_unchecked(dated_key, now_utc=now_utc)
                    if loaded is None:
                        return None
                    built_at, base = loaded
                    self._set_ram_latest(latest_key, built_at, base)

        payload = dict(base)
        payload["cached"] = True
        curated_set = {spec.symbol for spec in ALL_CURATED_INSTRUMENTS}
        extras = [s for s in extra_symbols if s not in curated_set]
        if extras:
            base_as_of = str(payload.get("as_of_date") or as_of_date)
            try:
                base_dt = datetime.fromisoformat(base_as_of).replace(tzinfo=UTC)
                now_epoch = floor_utc_day(int(base_dt.timestamp())) + 2 * DAY_SECONDS - 1
            except ValueError:
                base_as_of = as_of_date
                now_epoch = floor_utc_day(int(now_utc.timestamp())) + DAY_SECONDS - 1
            extra_scanned, extra_missing, extra_items = await self._scan_extras(
                extras, sids, now_epoch, base_as_of, bypass_cache=refresh
            )
            entries = list(payload["entries"]) + extra_items
            payload = self._assemble(
                as_of_date=base_as_of,
                built_at=built_at,
                cached=True,
                scanned=int(payload["scanned_count"]) + extra_scanned,
                missing=int(payload["missing_data_count"]) + extra_missing,
                total_universe=int(payload["total_universe_count"]) + len(extras),
                strategy_ids=sids,
                entries=entries,
            )

        etag = self._compute_etag(payload, sids, extras)
        return RecentEntriesSnapshotResult(
            payload=payload,
            etag=etag,
            built_at=built_at,
            from_ram=from_ram,
        )

    async def stream_recent_entries(
        self, request: RecentEntriesStreamRequest
    ) -> AsyncIterator[bytes]:
        """Yield NDJSON frames: meta, progress*, result, done (or error)."""
        started = time.monotonic()
        request_id = uuid.uuid4().hex[:12]
        try:
            async for frame in self._stream(request, request_id, started):
                yield frame
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Recent-entries stream failed: %s", exc)
            yield _format_ndjson_line(
                {
                    "type": "error",
                    "code": "RECENT_ENTRIES_FAILED",
                    "message": "Recent entries calculation failed.",
                }
            )

    async def _stream(
        self, request: RecentEntriesStreamRequest, request_id: str, started: float
    ) -> AsyncIterator[bytes]:
        now_utc = self._utc_clock()
        now_utc = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
        now_epoch = floor_utc_day(int(now_utc.timestamp())) + DAY_SECONDS - 1
        as_of_date = (now_utc - timedelta(days=1)).date().isoformat()
        strategy_ids = list(request.strategy_ids) if request.strategy_ids else list(STRATEGY_IDS)
        key = self._cache_key(strategy_ids, as_of_date)
        latest_key = self._latest_cache_key(strategy_ids)
        universe = [spec.symbol for spec in ALL_CURATED_INSTRUMENTS]
        curated_set = set(universe)
        extras = [s for s in request.extra_symbols if s not in curated_set]

        yield _format_ndjson_line(
            {
                "type": "meta",
                "request_id": request_id,
                "as_of_date": as_of_date,
                "total_universe_count": len(universe) + len(extras),
                "strategies": [
                    {
                        "strategy_id": d.strategy_id,
                        "name": d.name,
                        "short_name": d.short_name,
                    }
                    for d in get_all_strategies()
                    if d.strategy_id in strategy_ids
                ],
            }
        )

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            refresh_allowed = False
            if request.refresh:
                last = self._last_refresh.get(key)
                refresh_allowed = (
                    last is None or (time.monotonic() - last) >= self._refresh_cooldown
                )
            base: dict[str, Any] | None = None
            if not refresh_allowed:
                base = self._get_ram(key, now_utc)
                if base is None:
                    base = await self._load_persistent(key, now_utc)
            cached = base is not None
            built_at = now_utc
            if base is None:
                if refresh_allowed:
                    self._last_refresh[key] = time.monotonic()
                total = len(universe)
                step = max(1, _PROGRESS_EVERY)
                processed = 0
                scanned = 0
                missing = 0
                entries: list[dict[str, Any]] = []
                async for sym, ccy, records in self._scan(
                    universe, strategy_ids, now_epoch, as_of_date
                ):
                    processed += 1
                    if ccy is None or records is None:
                        missing += 1
                    else:
                        scanned += 1
                        entries.extend(self._items_for(sym, ccy, records))
                    if processed == total or processed % step == 0:
                        yield _format_ndjson_line(
                            {
                                "type": "progress",
                                "loaded": processed,
                                "total": total,
                                "stage": "scanning",
                            }
                        )
                base = self._assemble(
                    as_of_date=as_of_date,
                    built_at=built_at,
                    cached=False,
                    scanned=scanned,
                    missing=missing,
                    total_universe=total,
                    strategy_ids=strategy_ids,
                    entries=entries,
                )
                if total > 0 and (scanned / total) >= _MIN_VALID_RATIO_TO_CACHE:
                    self._set_ram(key, built_at, base)
                    self._set_ram_latest(latest_key, built_at, base)
                    await self._save_persistent_pair(
                        key, latest_key, built_at, base, raise_on_error=False
                    )
            else:
                built_at_raw = base.get("built_at")
                if isinstance(built_at_raw, str):
                    try:
                        built_at = datetime.fromisoformat(built_at_raw)
                    except ValueError:
                        built_at = now_utc

        payload = dict(base)
        payload["cached"] = cached
        if extras:
            entries = list(payload["entries"])
            scanned = int(payload["scanned_count"])
            missing = int(payload["missing_data_count"])
            async for sym, ccy, records in self._scan(extras, strategy_ids, now_epoch, as_of_date):
                if ccy is None or records is None:
                    missing += 1
                else:
                    scanned += 1
                    entries.extend(self._items_for(sym, ccy, records))
            payload = self._assemble(
                as_of_date=as_of_date,
                built_at=built_at,
                cached=cached,
                scanned=scanned,
                missing=missing,
                total_universe=len(universe) + len(extras),
                strategy_ids=strategy_ids,
                entries=entries,
            )

        yield _format_ndjson_line({"type": "result", "payload": payload})
        yield _format_ndjson_line(
            {
                "type": "done",
                "cached": cached,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }
        )
