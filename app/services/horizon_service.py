from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.instruments import get_instrument
from app.models import (
    HORIZON_ORDER,
    BuyHoldHorizonDescriptor,
    BuyHoldHorizonResult,
    BuyHoldHorizonsStreamRequest,
    HorizonId,
)
from app.services.market_service import MarketService, is_bundle_fresh
from app.storage.horizon_store import HorizonStore, NullHorizonStore
from app.strategies.dca_weekly import (
    STRATEGY_ID_DCA_WEEKLY,
    DcaWeeklyParams,
    prepare_dca_weekly_series,
    simulate_buy_hold_horizon_dca_weekly,
)
from app.strategies.ha_ma import (
    STRATEGY_ID_HA_MA_1M,
    HaMaParams,
    prepare_ha_ma_series,
    simulate_buy_hold_horizon_ha_ma,
)
from app.strategies.norm200 import (
    CALENDAR_DAYS_PER_YEAR,
    DAY_SECONDS,
    Norm200Params,
    floor_utc_day,
    iso_date_to_epoch,
    prepare_norm200_series,
    simulate_buy_hold_horizon,
    solve_xirr_pct_brent,
)

logger = logging.getLogger(__name__)

_HORIZON_OFFSETS: tuple[tuple[HorizonId, str, int], ...] = (
    ("ytd", "YTD", 0),
    ("y1", "Y-1", 1),
    ("y2", "Y-2", 2),
    ("y3", "Y-3", 3),
    ("y5", "Y-5", 5),
    ("y10", "Y-10", 10),
    ("y20", "Y-20", 20),
)
_CACHE_SCHEMA_VERSION = 3
_MIN_VALID_RATIO_TO_CACHE = 0.5
_MAX_EXCLUDED_SYMBOLS_LIST = 2000


def derive_horizons(reference_end_date: str) -> list[BuyHoldHorizonDescriptor]:
    """Derive the 7 dynamic calendar-year horizons anchored to reference_end_date."""
    ref_year = int(reference_end_date[:4])
    return [
        BuyHoldHorizonDescriptor(
            horizon_id=h_id,
            horizon_label=label,
            requested_start_date=f"{ref_year - offset}-01-01",
        )
        for h_id, label, offset in _HORIZON_OFFSETS
    ]


def _default_reference_end_date(now_utc: datetime) -> str:
    now = now_utc.replace(tzinfo=UTC) if now_utc.tzinfo is None else now_utc.astimezone(UTC)
    yesterday = (now - timedelta(days=1)).date()
    return yesterday.isoformat()


def _format_ndjson_line(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


@dataclass(slots=True)
class _HorizonAccumulator:
    descriptor: BuyHoldHorizonDescriptor
    eligible_count: int = 0
    missing_data_count: int = 0
    ineligible_symbols: list[str] = field(default_factory=list)
    entries_count: int = 0
    capital_deployed: float = 0.0
    entry_fees: float = 0.0
    current_value: float = 0.0
    bh_profit: float = 0.0
    start_year_end_date: str | None = None
    start_year_entries_count: int = 0
    start_year_capital_deployed: float = 0.0
    start_year_entry_fees: float = 0.0
    start_year_current_value: float = 0.0
    start_year_bh_profit: float = 0.0
    effective_start_date: str | None = None
    end_date: str | None = None
    first_entry_date: str | None = None
    cashflows_by_date: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _CachedHorizonEntry:
    built_at: datetime
    reference_end_date: str
    results_by_id: dict[str, dict[str, Any]]
    currency_code: str
    is_multi_currency: bool
    distinct_currencies: list[str]


class HorizonService:
    """Computes and streams pooled Multi-Horizon Buy & Hold Profit metrics."""

    def __init__(
        self,
        market_service: MarketService,
        horizon_store: HorizonStore | None = None,
        *,
        concurrency: int = 24,
        cache_max_entries: int = 128,
        sync_window_end_hour_utc: int = 2,
        sync_window_ttl_seconds: int = 1800,
        utc_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._market_service = market_service
        self._horizon_store: HorizonStore = horizon_store or NullHorizonStore()
        self._concurrency = max(1, min(concurrency, 64))
        self._cache_max_entries = max(8, cache_max_entries)
        self._sync_window_end_hour_utc = sync_window_end_hour_utc
        self._sync_window_ttl_seconds = sync_window_ttl_seconds
        self._utc_clock = utc_clock or (lambda: datetime.now(UTC))
        self._ram_cache: OrderedDict[str, _CachedHorizonEntry] = OrderedDict()

    def _build_cache_key(
        self,
        request: BuyHoldHorizonsStreamRequest,
        included_symbols: Sequence[str],
        reference_end_date: str,
    ) -> str:
        params = request.params
        if request.strategy_id == STRATEGY_ID_DCA_WEEKLY:
            param_list: list[float | int] = [
                round(params.allocation, 2),
                round(params.fee_pct, 4),
            ]
        else:
            param_list = [
                round(params.allocation, 2),
                round(params.fee_pct, 4),
                round(params.sl_pct, 2),
                int(params.time_stop_bars),
            ]
            if request.strategy_id != STRATEGY_ID_HA_MA_1M:
                param_list.append(round(params.re_arm_depth, 2))
        material = json.dumps(
            {
                "v": _CACHE_SCHEMA_VERSION,
                "s": request.strategy_id,
                "ref": reference_end_date,
                "syms": sorted(included_symbols),
                "p": param_list,
            },
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def _get_ram_cache(self, cache_key: str, now_utc: datetime) -> _CachedHorizonEntry | None:
        entry = self._ram_cache.get(cache_key)
        if entry is None:
            return None
        if not is_bundle_fresh(
            entry.built_at,
            now_utc,
            sync_end_hour_utc=self._sync_window_end_hour_utc,
            sync_window_ttl_seconds=self._sync_window_ttl_seconds,
        ):
            self._ram_cache.pop(cache_key, None)
            return None
        self._ram_cache.move_to_end(cache_key)
        return entry

    def _set_ram_cache(self, cache_key: str, entry: _CachedHorizonEntry) -> None:
        self._ram_cache[cache_key] = entry
        self._ram_cache.move_to_end(cache_key)
        while len(self._ram_cache) > self._cache_max_entries:
            self._ram_cache.popitem(last=False)

    async def _load_persistent_cache(
        self, cache_key: str, now_utc: datetime
    ) -> _CachedHorizonEntry | None:
        try:
            blob = await self._horizon_store.load_cache(cache_key)
        except Exception as exc:  # cache is best-effort; never fail the stream on read errors
            logger.warning("Horizon store read failed for '%s': %s", cache_key[:12], exc)
            return None
        if blob is None:
            return None
        if not is_bundle_fresh(
            blob.updated_at,
            now_utc,
            sync_end_hour_utc=self._sync_window_end_hour_utc,
            sync_window_ttl_seconds=self._sync_window_ttl_seconds,
        ):
            return None
        data = blob.payload
        if data.get("schema_version") != _CACHE_SCHEMA_VERSION:
            return None
        results_by_id = data.get("results_by_id")
        ref_date = data.get("reference_end_date")
        currencies = data.get("distinct_currencies")
        if (
            not isinstance(results_by_id, dict)
            or not isinstance(ref_date, str)
            or not isinstance(currencies, list)
        ):
            return None
        return _CachedHorizonEntry(
            built_at=blob.updated_at,
            reference_end_date=ref_date,
            results_by_id=results_by_id,
            currency_code=str(data.get("currency_code", "USD")),
            is_multi_currency=bool(data.get("is_multi_currency", False)),
            distinct_currencies=[str(c) for c in currencies],
        )

    async def _save_persistent_cache(
        self,
        cache_key: str,
        entry: _CachedHorizonEntry,
    ) -> None:
        payload: dict[str, Any] = {
            "schema_version": _CACHE_SCHEMA_VERSION,
            "reference_end_date": entry.reference_end_date,
            "currency_code": entry.currency_code,
            "is_multi_currency": entry.is_multi_currency,
            "distinct_currencies": entry.distinct_currencies,
            "results_by_id": entry.results_by_id,
        }
        try:
            await self._horizon_store.save_cache(cache_key, payload, entry.built_at)
        except Exception as exc:  # cache is best-effort; never fail the stream on write errors
            logger.warning("Horizon store write skipped for '%s': %s", cache_key[:12], exc)

    def _resolve_currency_metadata(
        self, included_symbols: Sequence[str], loaded_currencies: Sequence[str] | None = None
    ) -> tuple[str, bool, list[str]]:
        if loaded_currencies is not None:
            distinct = sorted({c.strip().upper() or "USD" for c in loaded_currencies})
        else:
            seen: set[str] = set()
            for sym in included_symbols:
                spec = get_instrument(sym)
                if spec is not None and spec.currency:
                    seen.add(spec.currency.strip().upper() or "USD")
            distinct = sorted(seen) if seen else ["USD"]
        is_multi = len(distinct) > 1
        code = "NOM" if is_multi else (distinct[0] if distinct else "USD")
        return code, is_multi, distinct

    def _finalize_horizon(
        self,
        acc: _HorizonAccumulator,
        *,
        market_total_assets: int,
        user_excluded_count: int,
    ) -> BuyHoldHorizonResult:
        history_excluded = acc.ineligible_symbols
        total_excluded = user_excluded_count + len(history_excluded) + acc.missing_data_count

        if acc.eligible_count == 0:
            return BuyHoldHorizonResult(
                horizon_id=acc.descriptor.horizon_id,
                horizon_label=acc.descriptor.horizon_label,
                requested_start_date=acc.descriptor.requested_start_date,
                effective_start_date=None,
                end_date=None,
                elapsed_years=None,
                capital_span_days=None,
                status="no_eligible_assets",
                entries_count=0,
                capital_deployed=0.0,
                entry_fees=0.0,
                current_value=0.0,
                bh_profit=0.0,
                total_return_pct=None,
                xirr_pct=None,
                eligible_count=0,
                market_total_assets=market_total_assets,
                excluded_count=total_excluded,
                excluded_symbols=history_excluded[:_MAX_EXCLUDED_SYMBOLS_LIST],
                missing_data_count=acc.missing_data_count,
            )

        elapsed_years: float | None = None
        if acc.end_date is not None:
            ref_start = acc.effective_start_date or acc.descriptor.requested_start_date
            start_ep = iso_date_to_epoch(ref_start)
            end_ep = iso_date_to_epoch(acc.end_date)
            elapsed_years = max(
                0.0, (end_ep - start_ep) / (float(DAY_SECONDS) * CALENDAR_DAYS_PER_YEAR)
            )

        if acc.entries_count == 0 or acc.capital_deployed <= 0.0:
            return BuyHoldHorizonResult(
                horizon_id=acc.descriptor.horizon_id,
                horizon_label=acc.descriptor.horizon_label,
                requested_start_date=acc.descriptor.requested_start_date,
                effective_start_date=acc.effective_start_date,
                end_date=acc.end_date,
                elapsed_years=round(elapsed_years, 4) if elapsed_years is not None else None,
                capital_span_days=0,
                status="zero_entries",
                entries_count=0,
                capital_deployed=0.0,
                entry_fees=0.0,
                current_value=0.0,
                bh_profit=0.0,
                total_return_pct=None,
                xirr_pct=None,
                start_year_end_date=acc.start_year_end_date,
                eligible_count=acc.eligible_count,
                market_total_assets=market_total_assets,
                excluded_count=total_excluded,
                excluded_symbols=history_excluded[:_MAX_EXCLUDED_SYMBOLS_LIST],
                missing_data_count=acc.missing_data_count,
            )

        total_return_pct = (acc.bh_profit / acc.capital_deployed) * 100.0
        capital_span_days: int | None = None
        xirr_pct: float | None = None
        if acc.first_entry_date is not None and acc.end_date is not None:
            first_ep = iso_date_to_epoch(acc.first_entry_date)
            end_ep = iso_date_to_epoch(acc.end_date)
            capital_span_days = max(0, (end_ep - first_ep) // DAY_SECONDS)
            xirr_pct = solve_xirr_pct_brent(acc.cashflows_by_date)

        start_year_return_pct: float | None = None
        if acc.start_year_entries_count > 0 and acc.start_year_capital_deployed > 0.0:
            start_year_return_pct = round(
                (acc.start_year_bh_profit / acc.start_year_capital_deployed) * 100.0, 6
            )

        return BuyHoldHorizonResult(
            horizon_id=acc.descriptor.horizon_id,
            horizon_label=acc.descriptor.horizon_label,
            requested_start_date=acc.descriptor.requested_start_date,
            effective_start_date=acc.effective_start_date,
            end_date=acc.end_date,
            elapsed_years=round(elapsed_years, 4) if elapsed_years is not None else None,
            capital_span_days=capital_span_days,
            status="ready",
            entries_count=acc.entries_count,
            capital_deployed=round(acc.capital_deployed, 6),
            entry_fees=round(acc.entry_fees, 6),
            current_value=round(acc.current_value, 6),
            bh_profit=round(acc.bh_profit, 6),
            total_return_pct=round(total_return_pct, 6),
            xirr_pct=round(xirr_pct, 6) if xirr_pct is not None else None,
            start_year_end_date=acc.start_year_end_date,
            start_year_entries_count=acc.start_year_entries_count,
            start_year_capital_deployed=round(acc.start_year_capital_deployed, 6),
            start_year_entry_fees=round(acc.start_year_entry_fees, 6),
            start_year_current_value=round(acc.start_year_current_value, 6),
            start_year_bh_profit=round(acc.start_year_bh_profit, 6),
            start_year_return_pct=start_year_return_pct,
            eligible_count=acc.eligible_count,
            market_total_assets=market_total_assets,
            excluded_count=total_excluded,
            excluded_symbols=history_excluded[:_MAX_EXCLUDED_SYMBOLS_LIST],
            missing_data_count=acc.missing_data_count,
        )

    async def stream_horizons(
        self,
        request: BuyHoldHorizonsStreamRequest,
    ) -> AsyncIterator[bytes]:
        """Yield NDJSON frames: meta, progress*, horizon*, done."""
        started_mono = time.monotonic()
        request_id = uuid.uuid4().hex[:12]
        now_utc = self._utc_clock()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        else:
            now_utc = now_utc.astimezone(UTC)

        now_epoch = floor_utc_day(int(now_utc.timestamp())) + DAY_SECONDS - 1
        reference_end_date = _default_reference_end_date(now_utc)
        all_horizons = derive_horizons(reference_end_date)

        filter_ids = set(request.horizon_ids) if request.horizon_ids else None
        selected_horizons = (
            [h for h in all_horizons if h.horizon_id in filter_ids] if filter_ids else all_horizons
        )
        # Preserve canonical order
        selected_horizons.sort(key=lambda h: HORIZON_ORDER.index(h.horizon_id))

        excluded_set = set(request.excluded_symbols)
        market_total_assets = len(request.symbols)
        included_symbols = [sym for sym in request.symbols if sym not in excluded_set]
        user_excluded_count = market_total_assets - len(included_symbols)
        selection_mode = "custom_subset" if user_excluded_count > 0 else "all"

        is_full_request = filter_ids is None or len(filter_ids) == len(all_horizons)
        cache_key = self._build_cache_key(request, included_symbols, reference_end_date)

        # Fast-path cache check for full requests (RAM first, then persistent GCS/disk)
        cached_entry: _CachedHorizonEntry | None = None
        if is_full_request and included_symbols:
            cached_entry = self._get_ram_cache(cache_key, now_utc)
            if cached_entry is None:
                cached_entry = await self._load_persistent_cache(cache_key, now_utc)
                if cached_entry is not None:
                    self._set_ram_cache(cache_key, cached_entry)

        if cached_entry is not None:
            meta_frame = {
                "type": "meta",
                "request_id": request_id,
                "strategy_id": request.strategy_id,
                "scope_kind": request.scope_kind,
                "scope_id": request.scope_id,
                "reference_end_date": cached_entry.reference_end_date,
                "market_total_assets": market_total_assets,
                "excluded_count": user_excluded_count,
                "currency_code": cached_entry.currency_code,
                "is_multi_currency": cached_entry.is_multi_currency,
                "distinct_currencies": cached_entry.distinct_currencies,
                "buy_per_trade": request.params.allocation,
                "selection_mode": selection_mode,
                "horizons": [h.model_dump() for h in selected_horizons],
                "cache_hit": True,
                "as_of_utc": cached_entry.built_at.isoformat(),
            }
            yield _format_ndjson_line(meta_frame)
            completed = 0
            for h in selected_horizons:
                cached_h = cached_entry.results_by_id.get(h.horizon_id)
                if cached_h is not None:
                    hist_excl = len(cached_h.get("excluded_symbols", ()))
                    missing_cnt = int(cached_h.get("missing_data_count", 0))
                    overlaid = {
                        **cached_h,
                        "market_total_assets": market_total_assets,
                        "excluded_count": user_excluded_count + hist_excl + missing_cnt,
                    }
                    yield _format_ndjson_line({"type": "horizon", "horizon": overlaid})
                    completed += 1
            duration_ms = int((time.monotonic() - started_mono) * 1000)
            yield _format_ndjson_line(
                {
                    "type": "done",
                    "completed_horizons": completed,
                    "failed_horizons": len(selected_horizons) - completed,
                    "duration_ms": duration_ms,
                }
            )
            return

        currency_code, is_multi_currency, distinct_currencies = self._resolve_currency_metadata(
            included_symbols
        )
        meta_frame = {
            "type": "meta",
            "request_id": request_id,
            "strategy_id": request.strategy_id,
            "scope_kind": request.scope_kind,
            "scope_id": request.scope_id,
            "reference_end_date": reference_end_date,
            "market_total_assets": market_total_assets,
            "excluded_count": user_excluded_count,
            "currency_code": currency_code,
            "is_multi_currency": is_multi_currency,
            "distinct_currencies": distinct_currencies,
            "buy_per_trade": request.params.allocation,
            "selection_mode": selection_mode,
            "horizons": [h.model_dump() for h in selected_horizons],
            "cache_hit": False,
            "as_of_utc": now_utc.isoformat(),
        }
        yield _format_ndjson_line(meta_frame)

        # Empty selection short-circuit
        if not included_symbols:
            for h in selected_horizons:
                empty_res = BuyHoldHorizonResult(
                    horizon_id=h.horizon_id,
                    horizon_label=h.horizon_label,
                    requested_start_date=h.requested_start_date,
                    status="no_eligible_assets",
                    market_total_assets=market_total_assets,
                    excluded_count=user_excluded_count,
                )
                yield _format_ndjson_line({"type": "horizon", "horizon": empty_res.model_dump()})
            duration_ms = int((time.monotonic() - started_mono) * 1000)
            yield _format_ndjson_line(
                {
                    "type": "done",
                    "completed_horizons": len(selected_horizons),
                    "failed_horizons": 0,
                    "duration_ms": duration_ms,
                }
            )
            return

        is_ha_ma = request.strategy_id == STRATEGY_ID_HA_MA_1M
        is_dca_weekly = request.strategy_id == STRATEGY_ID_DCA_WEEKLY
        norm_params = Norm200Params(
            allocation=request.params.allocation,
            fee_pct=request.params.fee_pct,
            sl_pct=request.params.sl_pct,
            time_stop_bars=request.params.time_stop_bars,
            re_arm_depth=request.params.re_arm_depth,
        )
        ha_ma_params = HaMaParams(
            allocation=request.params.allocation,
            fee_pct=request.params.fee_pct,
            sl_pct=request.params.sl_pct,
            time_stop_bars=request.params.time_stop_bars,
        )
        dca_weekly_params = DcaWeeklyParams(
            allocation=request.params.allocation,
            fee_pct=request.params.fee_pct,
        )
        accumulators = {h.horizon_id: _HorizonAccumulator(descriptor=h) for h in selected_horizons}
        loaded_currencies: list[str] = []
        valid_loaded_symbols = 0
        total_symbols = len(included_symbols)
        sem = asyncio.Semaphore(self._concurrency)

        def _simulate_symbol(
            candles: list[Any],
        ) -> list[tuple[HorizonId, Any]]:
            results: list[tuple[HorizonId, Any]] = []
            if is_dca_weekly:
                prepared_dca = prepare_dca_weekly_series(candles, now_epoch_seconds=now_epoch)
                for h in selected_horizons:
                    res = simulate_buy_hold_horizon_dca_weekly(
                        prepared_dca,
                        dca_weekly_params,
                        h.requested_start_date,
                        strict_pre_start_gate=True,
                    )
                    results.append((h.horizon_id, res))
                return results
            if is_ha_ma:
                prepared_ha = prepare_ha_ma_series(candles, now_epoch_seconds=now_epoch)
                for h in selected_horizons:
                    res = simulate_buy_hold_horizon_ha_ma(
                        prepared_ha,
                        ha_ma_params,
                        h.requested_start_date,
                        strict_pre_start_gate=True,
                    )
                    results.append((h.horizon_id, res))
                return results
            prepared = prepare_norm200_series(candles, now_epoch_seconds=now_epoch)
            for h in selected_horizons:
                res = simulate_buy_hold_horizon(
                    prepared,
                    norm_params,
                    h.requested_start_date,
                    strict_pre_start_gate=True,
                )
                results.append((h.horizon_id, res))
            return results

        async def _process_one(
            sym: str,
        ) -> tuple[str, str | None, list[tuple[HorizonId, Any]] | None]:
            async with sem:
                try:
                    ccy, snap = await self._market_service.load_daily_snapshot_for_strategy(sym)
                    if snap is None or not snap.candles:
                        return sym, None, None
                    # Offload CPU-bound indicator + state-machine work; release candles right after.
                    sym_results = await asyncio.to_thread(_simulate_symbol, snap.candles)
                except Exception as exc:
                    # One bad symbol must not abort the whole NDJSON stream (no `done` frame).
                    logger.warning("Horizon simulation skipped for '%s': %s", sym, exc)
                    return sym, None, None
                return sym, ccy, sym_results

        tasks = [asyncio.create_task(_process_one(sym)) for sym in included_symbols]
        processed = 0
        progress_step = max(1, total_symbols // 10)
        try:
            for coro in asyncio.as_completed(tasks):
                sym, ccy, sym_results = await coro
                processed += 1
                if ccy is None or sym_results is None:
                    for acc in accumulators.values():
                        acc.missing_data_count += 1
                else:
                    valid_loaded_symbols += 1
                    loaded_currencies.append(ccy)
                    for h_id, res in sym_results:
                        acc = accumulators[h_id]
                        if not res.eligible:
                            acc.ineligible_symbols.append(sym)
                            continue
                        acc.eligible_count += 1
                        if res.effective_start_date is not None and (
                            acc.effective_start_date is None
                            or res.effective_start_date < acc.effective_start_date
                        ):
                            acc.effective_start_date = res.effective_start_date
                        if res.end_date is not None and (
                            acc.end_date is None or res.end_date > acc.end_date
                        ):
                            acc.end_date = res.end_date
                        if res.start_year_end_date is not None and (
                            acc.start_year_end_date is None
                            or res.start_year_end_date > acc.start_year_end_date
                        ):
                            acc.start_year_end_date = res.start_year_end_date
                        if res.start_year_entry_count > 0:
                            acc.start_year_entries_count += res.start_year_entry_count
                            acc.start_year_capital_deployed += res.start_year_capital_deployed
                            acc.start_year_entry_fees += res.start_year_entry_fees
                            acc.start_year_current_value += res.start_year_current_value
                            acc.start_year_bh_profit += res.start_year_bh_profit
                        if res.entry_count > 0:
                            acc.entries_count += res.entry_count
                            acc.capital_deployed += res.capital_deployed
                            acc.entry_fees += res.entry_fees
                            acc.current_value += res.current_value
                            acc.bh_profit += res.bh_profit
                            if res.first_entry_date is not None and (
                                acc.first_entry_date is None
                                or res.first_entry_date < acc.first_entry_date
                            ):
                                acc.first_entry_date = res.first_entry_date
                            for d_iso, amt in res.cashflows_by_date.items():
                                acc.cashflows_by_date[d_iso] = (
                                    acc.cashflows_by_date.get(d_iso, 0.0) + amt
                                )

                if processed == total_symbols or processed % progress_step == 0:
                    yield _format_ndjson_line(
                        {
                            "type": "progress",
                            "loaded": processed,
                            "total": total_symbols,
                            "stage": "simulating",
                        }
                    )
        finally:
            pending = [t for t in tasks if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        # Emit horizon results (solve Brent XIRR off the event loop)
        results_by_id: dict[str, dict[str, Any]] = {}
        completed = 0
        failed = 0
        for h in selected_horizons:
            acc = accumulators[h.horizon_id]
            try:
                finalized = await asyncio.to_thread(
                    self._finalize_horizon,
                    acc,
                    market_total_assets=market_total_assets,
                    user_excluded_count=user_excluded_count,
                )
                payload = finalized.model_dump()
                results_by_id[h.horizon_id] = payload
                completed += 1
                yield _format_ndjson_line({"type": "horizon", "horizon": payload})
            except Exception as exc:
                logger.exception("Failed finalizing horizon '%s': %s", h.horizon_id, exc)
                failed += 1
                err_payload = BuyHoldHorizonResult(
                    horizon_id=h.horizon_id,
                    horizon_label=h.horizon_label,
                    requested_start_date=h.requested_start_date,
                    status="error",
                    market_total_assets=market_total_assets,
                    excluded_count=user_excluded_count,
                    error="Calculation failed for this horizon.",
                ).model_dump()
                yield _format_ndjson_line({"type": "horizon", "horizon": err_payload})

        # Persist cache only on full, healthy builds
        valid_ratio = (valid_loaded_symbols / total_symbols) if total_symbols > 0 else 0.0
        if is_full_request and failed == 0 and valid_ratio >= _MIN_VALID_RATIO_TO_CACHE:
            final_ccy, final_multi, final_distinct = self._resolve_currency_metadata(
                included_symbols, loaded_currencies
            )
            entry = _CachedHorizonEntry(
                built_at=now_utc,
                reference_end_date=reference_end_date,
                results_by_id=results_by_id,
                currency_code=final_ccy,
                is_multi_currency=final_multi,
                distinct_currencies=final_distinct,
            )
            self._set_ram_cache(cache_key, entry)
            await self._save_persistent_cache(cache_key, entry)

        duration_ms = int((time.monotonic() - started_mono) * 1000)
        yield _format_ndjson_line(
            {
                "type": "done",
                "completed_horizons": completed,
                "failed_horizons": failed,
                "duration_ms": duration_ms,
            }
        )
