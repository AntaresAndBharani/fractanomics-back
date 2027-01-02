from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from app.strategies.norm200 import (
    BuyHoldHorizonAssetResult,
    epoch_to_iso_date,
    floor_utc_day,
    iso_date_to_epoch,
)
from app.strategies.types import CandleLike

STRATEGY_ID_DCA_WEEKLY = "dca_weekly"
DEFAULT_DCA_WEEKLY_ALLOCATION = 50.0


@dataclass(frozen=True, slots=True)
class DcaWeeklyParams:
    """Parameters for Weekly DCA (Friday or last working day) strategy."""

    allocation: float = DEFAULT_DCA_WEEKLY_ALLOCATION
    fee_pct: float = 0.0

    def sanitized(self) -> DcaWeeklyParams:
        def _clamp(value: float, lo: float, hi: float) -> float:
            if not math.isfinite(value):
                return lo
            return min(hi, max(lo, value))

        return DcaWeeklyParams(
            allocation=round(_clamp(self.allocation, 10.0, 10_000_000.0), 2),
            fee_pct=round(_clamp(self.fee_pct, 0.0, 5.0), 4),
        )


@dataclass(frozen=True, slots=True)
class PreparedDcaWeeklySeries:
    """Precomputed closed 1D bars and eligible weekly buy bar indices."""

    times: list[int]
    isos: list[str]
    closes: list[float]
    buy_bar_indices: list[int]
    last_bar_iso: str | None
    last_close: float | None
    has_sufficient_history: bool


def _utc_date(epoch_seconds: int) -> date:
    return datetime.fromtimestamp(floor_utc_day(epoch_seconds), tz=UTC).date()


def prepare_dca_weekly_series(
    candles: Sequence[CandleLike],
    *,
    now_epoch_seconds: int | None = None,
) -> PreparedDcaWeeklySeries:
    """Filter strictly closed 1D bars and select each completed week's last Mon-Fri bar.

    Rules:
    - Applies uniformly to 5-day and 7-day (crypto) instruments: Sat/Sun bars are ignored.
    - Groups Mon-Fri bars by Monday-aligned ISO week and picks the latest closed bar
      (Friday normally, or Thursday/earlier when Friday is a market holiday).
    - Skips the in-progress current UTC week when today is Mon-Fri so a partial week
      never buys prematurely before Friday closes.
    """
    now_epoch = (
        int(now_epoch_seconds)
        if now_epoch_seconds is not None
        else int(datetime.now(UTC).timestamp())
    )
    today_utc_epoch = floor_utc_day(now_epoch)
    today_date = _utc_date(today_utc_epoch)
    today_weekday = today_date.weekday()
    today_week_monday = today_date - timedelta(days=today_weekday)

    closed = [c for c in candles if floor_utc_day(c.time) < today_utc_epoch]
    closed.sort(key=lambda c: c.time)

    # Deduplicate same UTC day timestamps keeping the latest entry.
    deduped: list[CandleLike] = []
    for bar in closed:
        day_epoch = floor_utc_day(bar.time)
        if deduped and floor_utc_day(deduped[-1].time) == day_epoch:
            deduped[-1] = bar
        else:
            deduped.append(bar)

    n = len(deduped)
    if n == 0:
        return PreparedDcaWeeklySeries(
            times=[],
            isos=[],
            closes=[],
            buy_bar_indices=[],
            last_bar_iso=None,
            last_close=None,
            has_sufficient_history=False,
        )

    times = [c.time for c in deduped]
    isos = [epoch_to_iso_date(t) for t in times]
    closes = [float(c.close) for c in deduped]

    # Map Monday-aligned ISO week -> latest closed Mon-Fri bar index.
    last_bar_by_week: dict[date, int] = {}
    for i in range(n):
        bar_date = _utc_date(times[i])
        wd = bar_date.weekday()
        if wd > 4:
            # Ignore Saturday (5) and Sunday (6) bars even for 7-day crypto.
            continue
        week_monday = bar_date - timedelta(days=wd)
        if week_monday == today_week_monday and today_weekday <= 4:
            # Current week is still in progress (Mon-Fri UTC); wait until Friday closes.
            continue
        last_bar_by_week[week_monday] = i

    buy_bar_indices = [last_bar_by_week[wk] for wk in sorted(last_bar_by_week)]
    last_close = closes[-1]
    has_valid_last_close = math.isfinite(last_close) and last_close > 0.0

    return PreparedDcaWeeklySeries(
        times=times,
        isos=isos,
        closes=closes,
        buy_bar_indices=buy_bar_indices,
        last_bar_iso=isos[-1],
        last_close=last_close if has_valid_last_close else None,
        has_sufficient_history=has_valid_last_close and n >= 1,
    )


def simulate_buy_hold_horizon_dca_weekly(
    prepared: PreparedDcaWeeklySeries,
    params: DcaWeeklyParams,
    horizon_start_iso: str,
    *,
    strict_pre_start_gate: bool = True,
) -> BuyHoldHorizonAssetResult:
    """Simulate Weekly DCA Buy & Hold Profit for one Jan-1 horizon."""
    n = len(prepared.times)
    if n == 0 or not prepared.has_sufficient_history or prepared.last_close is None:
        return BuyHoldHorizonAssetResult(
            eligible=False,
            effective_start_date=None,
            end_date=prepared.last_bar_iso,
            first_entry_date=None,
            entry_count=0,
            capital_deployed=0.0,
            entry_fees=0.0,
            current_value=0.0,
            bh_profit=0.0,
        )

    start_epoch = iso_date_to_epoch(horizon_start_iso)
    start_year = int(horizon_start_iso[:4])
    next_year_epoch = iso_date_to_epoch(f"{start_year + 1:04d}-01-01")

    times = prepared.times
    isos = prepared.isos
    closes = prepared.closes

    first_bar_idx: int | None = None
    for idx, bar_time in enumerate(times):
        if bar_time >= start_epoch:
            first_bar_idx = idx
            break

    if first_bar_idx is None:
        return BuyHoldHorizonAssetResult(
            eligible=False,
            effective_start_date=None,
            end_date=prepared.last_bar_iso,
            first_entry_date=None,
            entry_count=0,
            capital_deployed=0.0,
            entry_fees=0.0,
            current_value=0.0,
            bh_profit=0.0,
        )

    if strict_pre_start_gate and first_bar_idx < 1:
        return BuyHoldHorizonAssetResult(
            eligible=False,
            effective_start_date=None,
            end_date=prepared.last_bar_iso,
            first_entry_date=None,
            entry_count=0,
            capital_deployed=0.0,
            entry_fees=0.0,
            current_value=0.0,
            bh_profit=0.0,
        )

    p = params.sanitized()
    allocation = p.allocation
    fee_rate = p.fee_pct / 100.0

    start_year_last_close: float | None = None
    start_year_end_date: str | None = None
    for i in range(first_bar_idx, n):
        bar_time = times[i]
        if bar_time >= next_year_epoch:
            break
        bar_close = closes[i]
        if math.isfinite(bar_close) and bar_close > 0.0:
            start_year_last_close = bar_close
            start_year_end_date = isos[i]

    entry_count = 0
    total_qty = 0.0
    capital_deployed = 0.0
    entry_fees = 0.0
    first_entry_date: str | None = None
    cashflows_by_date: dict[str, float] = {}

    start_year_entry_count = 0
    start_year_qty = 0.0
    start_year_capital_deployed = 0.0
    start_year_entry_fees = 0.0

    for idx in prepared.buy_bar_indices:
        bar_time = times[idx]
        if bar_time < start_epoch:
            continue
        fill_price = closes[idx]
        if not (math.isfinite(fill_price) and fill_price > 0.0):
            continue

        entry_iso = isos[idx]
        qty = allocation / fill_price
        fee = allocation * fee_rate

        if first_entry_date is None:
            first_entry_date = entry_iso
        entry_count += 1
        total_qty += qty
        capital_deployed += allocation
        entry_fees += fee
        cashflows_by_date[entry_iso] = cashflows_by_date.get(entry_iso, 0.0) - (allocation + fee)

        if bar_time < next_year_epoch:
            start_year_entry_count += 1
            start_year_qty += qty
            start_year_capital_deployed += allocation
            start_year_entry_fees += fee

    last_close = prepared.last_close
    end_date = isos[-1]
    effective_start_date = isos[first_bar_idx]

    if entry_count == 0 or total_qty <= 0.0:
        return BuyHoldHorizonAssetResult(
            eligible=True,
            effective_start_date=effective_start_date,
            end_date=end_date,
            first_entry_date=None,
            entry_count=0,
            capital_deployed=0.0,
            entry_fees=0.0,
            current_value=0.0,
            bh_profit=0.0,
            cashflows_by_date={},
            start_year_end_date=start_year_end_date,
        )

    current_value = total_qty * last_close
    bh_profit = current_value - capital_deployed - entry_fees
    cashflows_by_date[end_date] = cashflows_by_date.get(end_date, 0.0) + current_value

    if start_year_entry_count > 0 and start_year_qty > 0.0 and start_year_last_close is not None:
        start_year_current_value = start_year_qty * start_year_last_close
        start_year_bh_profit = (
            start_year_current_value - start_year_capital_deployed - start_year_entry_fees
        )
        out_sy_entries = start_year_entry_count
        out_sy_capital = start_year_capital_deployed
        out_sy_fees = start_year_entry_fees
    else:
        start_year_current_value = 0.0
        start_year_bh_profit = 0.0
        out_sy_entries = 0
        out_sy_capital = 0.0
        out_sy_fees = 0.0

    return BuyHoldHorizonAssetResult(
        eligible=True,
        effective_start_date=effective_start_date,
        end_date=end_date,
        first_entry_date=first_entry_date,
        entry_count=entry_count,
        capital_deployed=capital_deployed,
        entry_fees=entry_fees,
        current_value=current_value,
        bh_profit=bh_profit,
        cashflows_by_date=cashflows_by_date,
        start_year_end_date=start_year_end_date,
        start_year_entry_count=out_sy_entries,
        start_year_capital_deployed=out_sy_capital,
        start_year_entry_fees=out_sy_fees,
        start_year_current_value=start_year_current_value,
        start_year_bh_profit=start_year_bh_profit,
    )
