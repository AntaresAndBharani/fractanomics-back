from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from app.strategies.norm200 import (
    DAY_SECONDS,
    BuyHoldHorizonAssetResult,
    epoch_to_iso_date,
    floor_utc_day,
    iso_date_to_epoch,
)
from app.strategies.types import (
    RECENT_ENTRY_LOOKBACK_DAYS,
    RECENT_SIGNAL_MAX_STALENESS_DAYS,
    CandleLike,
    RecentEntryRecord,
)

STRATEGY_ID_HA_MA_1M = "ha_ma_1m"
SMA_21 = 21
SMA_50 = 50
SMA_100 = 100
SMA_200 = 200


@dataclass(frozen=True, slots=True)
class HaMaParams:
    """Parameters for Monthly HA + Daily MA Stack strategy."""

    allocation: float = 100.0
    fee_pct: float = 0.0
    sl_pct: float = 50.0
    time_stop_bars: int = 252

    def sanitized(self) -> HaMaParams:
        def _clamp(value: float, lo: float, hi: float) -> float:
            if not math.isfinite(value):
                return lo
            return min(hi, max(lo, value))

        return HaMaParams(
            allocation=round(_clamp(self.allocation, 10.0, 10_000_000.0), 2),
            fee_pct=round(_clamp(self.fee_pct, 0.0, 5.0), 4),
            sl_pct=round(_clamp(self.sl_pct, 1.0, 99.0), 2),
            time_stop_bars=round(_clamp(float(self.time_stop_bars), 5.0, 2500.0)),
        )


@dataclass(frozen=True, slots=True)
class MonthlyHaCandle:
    """UTC calendar monthly OHLC bar with Heikin Ashi values and color."""

    year: int
    month: int
    time: int
    open: float
    high: float
    low: float
    close: float
    ha_open: float
    ha_high: float
    ha_low: float
    ha_close: float
    color: str  # "green" | "red" | "neutral"


@dataclass(frozen=True, slots=True)
class PreparedHaMaSeries:
    """Precomputed closed 1D bars, daily SMAs (21/50/100/200), and closed 1M HA candles."""

    times: list[int]
    isos: list[str]
    opens: list[float]
    highs: list[float]
    lows: list[float]
    closes: list[float]
    sma21: list[float | None]
    sma50: list[float | None]
    sma100: list[float | None]
    sma200: list[float | None]
    monthly_ha: list[MonthlyHaCandle]
    # For each daily bar i, index into monthly_ha if month ym(bar[i]) newly closed on bar i.
    newly_closed_month_index: list[int | None]
    earliest_ready_index: int | None
    last_bar_iso: str | None
    last_close: float | None
    has_sufficient_indicators: bool


@dataclass(slots=True)
class _OpenCohort:
    entry_bar_index: int
    entry_price: float
    active_stop_price: float
    pending_exit: bool = False
    pending_time_stop: bool = False


@dataclass(slots=True)
class _TrackedEntry:
    signal_date: str
    entry_date: str
    entry_price: float
    entry_bar_index: int
    active_stop_price: float
    pending_exit: bool = False
    pending_time_stop: bool = False
    status: str = "open"
    exit_date: str | None = None
    exit_price: float | None = None


def _utc_year_month(epoch_seconds: int) -> tuple[int, int]:
    dt = datetime.fromtimestamp(epoch_seconds, tz=UTC)
    return dt.year, dt.month


def _days_between(later_iso: str, earlier_iso: str) -> int:
    return (iso_date_to_epoch(later_iso) - iso_date_to_epoch(earlier_iso)) // DAY_SECONDS


def _calculate_sma(closes: Sequence[float], period: int) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if period <= 0 or n < period:
        return out
    prefix = [0.0] * (n + 1)
    invalid = [0] * (n + 1)
    for i, value in enumerate(closes):
        if math.isfinite(value):
            prefix[i + 1] = prefix[i] + value
            invalid[i + 1] = invalid[i]
        else:
            prefix[i + 1] = prefix[i]
            invalid[i + 1] = invalid[i] + 1
    for i in range(period - 1, n):
        if invalid[i + 1] == invalid[i + 1 - period]:
            avg = (prefix[i + 1] - prefix[i + 1 - period]) / float(period)
            if math.isfinite(avg):
                out[i] = avg
    return out


def _resample_monthly_ha(
    times: Sequence[int],
    opens: Sequence[float],
    highs: Sequence[float],
    lows: Sequence[float],
    closes: Sequence[float],
) -> tuple[list[MonthlyHaCandle], list[int]]:
    """Resample sorted UTC daily bars into calendar monthly bars and Heikin Ashi candles.

    Returns ``(monthly_ha_candles, daily_to_month_index)``.
    """
    n = len(times)
    if n == 0:
        return [], []

    monthly_raw: list[tuple[int, int, int, float, float, float, float]] = []
    daily_to_month_index: list[int] = [0] * n

    cur_ym = _utc_year_month(times[0])
    m_time = int(datetime(cur_ym[0], cur_ym[1], 1, tzinfo=UTC).timestamp())
    m_open = opens[0]
    m_high = highs[0]
    m_low = lows[0]
    m_close = closes[0]

    for i in range(1, n):
        ym = _utc_year_month(times[i])
        if ym != cur_ym:
            monthly_raw.append((cur_ym[0], cur_ym[1], m_time, m_open, m_high, m_low, m_close))
            cur_ym = ym
            m_time = int(datetime(cur_ym[0], cur_ym[1], 1, tzinfo=UTC).timestamp())
            m_open = opens[i]
            m_high = highs[i]
            m_low = lows[i]
            m_close = closes[i]
        else:
            if highs[i] > m_high:
                m_high = highs[i]
            if lows[i] < m_low:
                m_low = lows[i]
            m_close = closes[i]
        daily_to_month_index[i] = len(monthly_raw)

    monthly_raw.append((cur_ym[0], cur_ym[1], m_time, m_open, m_high, m_low, m_close))

    monthly_ha: list[MonthlyHaCandle] = []
    for k, (year, month, b_time, b_open, b_high, b_low, b_close) in enumerate(monthly_raw):
        ha_close = (b_open + b_high + b_low + b_close) / 4.0
        if k == 0:
            ha_open = (b_open + b_close) / 2.0
        else:
            prev = monthly_ha[k - 1]
            ha_open = (prev.ha_open + prev.ha_close) / 2.0
        ha_high = max(b_high, ha_open, ha_close)
        ha_low = min(b_low, ha_open, ha_close)
        if ha_close > ha_open:
            color = "green"
        elif ha_close < ha_open:
            color = "red"
        else:
            color = "neutral"
        monthly_ha.append(
            MonthlyHaCandle(
                year=year,
                month=month,
                time=b_time,
                open=b_open,
                high=b_high,
                low=b_low,
                close=b_close,
                ha_open=ha_open,
                ha_high=ha_high,
                ha_low=ha_low,
                ha_close=ha_close,
                color=color,
            )
        )

    return monthly_ha, daily_to_month_index


def prepare_ha_ma_series(
    candles: Sequence[CandleLike],
    *,
    now_epoch_seconds: int | None = None,
) -> PreparedHaMaSeries:
    """Filter strictly closed 1D bars and precompute daily SMAs + zero-lookahead 1M HA."""
    now_epoch = (
        int(now_epoch_seconds)
        if now_epoch_seconds is not None
        else int(datetime.now(UTC).timestamp())
    )
    today_utc_epoch = floor_utc_day(now_epoch)
    now_ym = _utc_year_month(today_utc_epoch)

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
        return PreparedHaMaSeries(
            times=[],
            isos=[],
            opens=[],
            highs=[],
            lows=[],
            closes=[],
            sma21=[],
            sma50=[],
            sma100=[],
            sma200=[],
            monthly_ha=[],
            newly_closed_month_index=[],
            earliest_ready_index=None,
            last_bar_iso=None,
            last_close=None,
            has_sufficient_indicators=False,
        )

    times = [c.time for c in deduped]
    isos = [epoch_to_iso_date(t) for t in times]
    opens = [float(c.open) for c in deduped]
    highs = [float(c.high) for c in deduped]
    lows = [float(c.low) for c in deduped]
    closes = [float(c.close) for c in deduped]

    sma21 = _calculate_sma(closes, SMA_21)
    sma50 = _calculate_sma(closes, SMA_50)
    sma100 = _calculate_sma(closes, SMA_100)
    sma200 = _calculate_sma(closes, SMA_200)

    monthly_ha, daily_to_month_index = _resample_monthly_ha(times, opens, highs, lows, closes)

    newly_closed_month_index: list[int | None] = [None] * n
    closed_month_count = 0
    for i in range(n):
        m_idx = daily_to_month_index[i]
        m_ym = (monthly_ha[m_idx].year, monthly_ha[m_idx].month)
        is_closed = (i + 1 < n and daily_to_month_index[i + 1] > m_idx) or (
            i == n - 1 and m_ym < now_ym
        )
        if is_closed:
            newly_closed_month_index[i] = m_idx
            closed_month_count = m_idx + 1

    earliest_ready_index: int | None = None
    seen_closed_months = 0
    for i in range(n):
        if newly_closed_month_index[i] is not None:
            seen_closed_months = newly_closed_month_index[i] + 1  # type: ignore[operator]
        if (
            seen_closed_months >= 2
            and sma21[i] is not None
            and sma50[i] is not None
            and sma100[i] is not None
            and sma200[i] is not None
        ):
            earliest_ready_index = i
            break

    has_sufficient = n >= SMA_200 and closed_month_count >= 2 and earliest_ready_index is not None

    return PreparedHaMaSeries(
        times=times,
        isos=isos,
        opens=opens,
        highs=highs,
        lows=lows,
        closes=closes,
        sma21=sma21,
        sma50=sma50,
        sma100=sma100,
        sma200=sma200,
        monthly_ha=monthly_ha,
        newly_closed_month_index=newly_closed_month_index,
        earliest_ready_index=earliest_ready_index,
        last_bar_iso=isos[-1],
        last_close=closes[-1],
        has_sufficient_indicators=has_sufficient,
    )


def _ma_stack_flags(prepared: PreparedHaMaSeries, idx: int) -> tuple[bool, bool, bool]:
    """Return ``(ready, bullish_stack, bearish_stack)`` for daily bar ``idx``."""
    s21 = prepared.sma21[idx]
    s50 = prepared.sma50[idx]
    s100 = prepared.sma100[idx]
    s200 = prepared.sma200[idx]
    if s21 is None or s50 is None or s100 is None or s200 is None:
        return False, False, False
    bullish = s21 > s200 and s50 > s200 and s100 > s200
    bearish = s21 < s200 and s50 < s200 and s100 < s200
    return True, bullish, bearish


def simulate_buy_hold_horizon_ha_ma(
    prepared: PreparedHaMaSeries,
    params: HaMaParams,
    horizon_start_iso: str,
    *,
    strict_pre_start_gate: bool = True,
) -> BuyHoldHorizonAssetResult:
    """Simulate Monthly HA + Daily MA Stack Buy & Hold Profit for one Jan-1 horizon."""
    n = len(prepared.times)
    if (
        n == 0
        or not prepared.has_sufficient_indicators
        or prepared.earliest_ready_index is None
        or prepared.last_close is None
    ):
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

    if strict_pre_start_gate:
        pre_start_idx = first_bar_idx - 1
        if pre_start_idx < prepared.earliest_ready_index:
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
    sl_multiplier = 1.0 - p.sl_pct / 100.0

    isos = prepared.isos
    opens = prepared.opens
    lows = prepared.lows
    closes = prepared.closes
    monthly_ha = prepared.monthly_ha
    newly_closed = prepared.newly_closed_month_index

    last_ha_color: str | None = None
    awaiting_entry_ma_stack = False
    awaiting_exit_ma_stack = False
    pending_entry: int | None = None
    open_cohorts: list[_OpenCohort] = []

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
    start_year_last_close: float | None = None
    start_year_end_date: str | None = None

    for i in range(n):
        bar_time = times[i]
        bar_open = opens[i]
        bar_low = lows[i]
        in_window = bar_time >= start_epoch
        in_start_year = in_window and bar_time < next_year_epoch

        # 1. Existing open cohorts: intrabar Initial Stop-Loss check (SL beats Exit)
        if open_cohorts:
            for idx in range(len(open_cohorts) - 1, -1, -1):
                if bar_low <= open_cohorts[idx].active_stop_price:
                    open_cohorts.pop(idx)

        # 2a. Pending Time Stops from bar i - 1
        if open_cohorts:
            for idx in range(len(open_cohorts) - 1, -1, -1):
                if open_cohorts[idx].pending_time_stop:
                    open_cohorts.pop(idx)

        # 2b. Pending Mirror Exit from bar i - 1
        if open_cohorts:
            for idx in range(len(open_cohorts) - 1, -1, -1):
                if open_cohorts[idx].pending_exit:
                    open_cohorts.pop(idx)

        # 2c. Reset exit wait if flat
        if not open_cohorts:
            awaiting_exit_ma_stack = False

        # 2d. Pending Entry from bar i - 1 (filled at bar.open)
        entry_sig = pending_entry
        pending_entry = None
        if entry_sig is not None and bar_open > 0.0:
            entry_price = bar_open
            qty = allocation / entry_price
            fee = allocation * fee_rate
            initial_stop = entry_price * sl_multiplier
            entry_iso = isos[i]

            if first_entry_date is None:
                first_entry_date = entry_iso
            entry_count += 1
            total_qty += qty
            capital_deployed += allocation
            entry_fees += fee
            cashflows_by_date[entry_iso] = cashflows_by_date.get(entry_iso, 0.0) - (
                allocation + fee
            )
            if in_start_year:
                start_year_entry_count += 1
                start_year_qty += qty
                start_year_capital_deployed += allocation
                start_year_entry_fees += fee

            if bar_low > initial_stop:
                open_cohorts.append(
                    _OpenCohort(
                        entry_bar_index=i,
                        entry_price=entry_price,
                        active_stop_price=initial_stop,
                    )
                )

        if in_start_year:
            bar_close = closes[i]
            if math.isfinite(bar_close) and bar_close > 0.0:
                start_year_last_close = bar_close
                start_year_end_date = isos[i]

        # 3. End-of-bar signal evaluation (strictly zero-lookahead closed months)
        m_idx = newly_closed[i]
        ma_ready, bullish_stack, bearish_stack = _ma_stack_flags(prepared, i)

        if not in_window:
            # Keep monthly HA color tracking warm prior to window start without firing trades.
            if m_idx is not None:
                m_color = monthly_ha[m_idx].color
                if m_color != "neutral":
                    last_ha_color = m_color
            continue

        if m_idx is not None:
            m_color = monthly_ha[m_idx].color
            if m_color == "green":
                if last_ha_color == "red":
                    awaiting_exit_ma_stack = False
                    if ma_ready and bullish_stack:
                        pending_entry = i
                        awaiting_entry_ma_stack = False
                    else:
                        awaiting_entry_ma_stack = True
                else:
                    awaiting_exit_ma_stack = False
                last_ha_color = "green"
            elif m_color == "red":
                if last_ha_color == "green":
                    awaiting_entry_ma_stack = False
                    if open_cohorts:
                        if ma_ready and bearish_stack:
                            for cohort in open_cohorts:
                                cohort.pending_exit = True
                            awaiting_exit_ma_stack = False
                        else:
                            awaiting_exit_ma_stack = True
                else:
                    awaiting_entry_ma_stack = False
                last_ha_color = "red"

        if ma_ready:
            if awaiting_entry_ma_stack and bullish_stack:
                pending_entry = i
                awaiting_entry_ma_stack = False
            if awaiting_exit_ma_stack and open_cohorts and bearish_stack:
                for cohort in open_cohorts:
                    cohort.pending_exit = True
                awaiting_exit_ma_stack = False

        for cohort in open_cohorts:
            if not cohort.pending_exit and (i - cohort.entry_bar_index) >= p.time_stop_bars:
                cohort.pending_time_stop = True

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


def extract_recent_entries_ha_ma(
    candles: Sequence[CandleLike],
    params: HaMaParams | None = None,
    *,
    as_of_date: str | None = None,
    lookback_days: int = RECENT_ENTRY_LOOKBACK_DAYS,
    max_signal_staleness_days: int = RECENT_SIGNAL_MAX_STALENESS_DAYS,
    now_epoch_seconds: int | None = None,
) -> list[RecentEntryRecord]:
    """Return recent executed entries and pending next-open signal for ha_ma_1m."""
    prepared = prepare_ha_ma_series(candles, now_epoch_seconds=now_epoch_seconds)
    n = len(prepared.times)
    if (
        n == 0
        or not prepared.has_sufficient_indicators
        or prepared.last_close is None
        or prepared.last_bar_iso is None
    ):
        return []

    p = (params or HaMaParams()).sanitized()
    sl_multiplier = 1.0 - p.sl_pct / 100.0
    isos = prepared.isos
    opens = prepared.opens
    lows = prepared.lows
    monthly_ha = prepared.monthly_ha
    newly_closed = prepared.newly_closed_month_index
    last_iso = prepared.last_bar_iso
    last_close = prepared.last_close
    ref_date = as_of_date or last_iso

    last_ha_color: str | None = None
    awaiting_entry_ma_stack = False
    awaiting_exit_ma_stack = False
    pending_entry: int | None = None
    open_cohorts: list[_TrackedEntry] = []
    tracked: list[_TrackedEntry] = []

    def _close(cohort: _TrackedEntry, status: str, exit_date: str, exit_price: float) -> None:
        cohort.status = status
        cohort.exit_date = exit_date
        cohort.exit_price = exit_price

    for i in range(n):
        bar_open = opens[i]
        bar_low = lows[i]

        for idx in range(len(open_cohorts) - 1, -1, -1):
            if bar_low <= open_cohorts[idx].active_stop_price:
                _close(
                    open_cohorts[idx],
                    "closed_sl",
                    isos[i],
                    open_cohorts[idx].active_stop_price,
                )
                open_cohorts.pop(idx)

        for idx in range(len(open_cohorts) - 1, -1, -1):
            if open_cohorts[idx].pending_time_stop:
                _close(open_cohorts[idx], "closed_time_stop", isos[i], bar_open)
                open_cohorts.pop(idx)

        for idx in range(len(open_cohorts) - 1, -1, -1):
            if open_cohorts[idx].pending_exit:
                _close(open_cohorts[idx], "closed_tp", isos[i], bar_open)
                open_cohorts.pop(idx)

        if not open_cohorts:
            awaiting_exit_ma_stack = False

        entry_sig = pending_entry
        pending_entry = None
        if entry_sig is not None and bar_open > 0.0:
            entry_price = bar_open
            initial_stop = entry_price * sl_multiplier
            cohort = _TrackedEntry(
                signal_date=isos[entry_sig],
                entry_date=isos[i],
                entry_price=entry_price,
                entry_bar_index=i,
                active_stop_price=initial_stop,
            )
            tracked.append(cohort)
            if bar_low > initial_stop:
                open_cohorts.append(cohort)
            else:
                _close(cohort, "closed_sl", isos[i], initial_stop)

        m_idx = newly_closed[i]
        ma_ready, bullish_stack, bearish_stack = _ma_stack_flags(prepared, i)

        if m_idx is not None:
            m_color = monthly_ha[m_idx].color
            if m_color == "green":
                if last_ha_color == "red":
                    awaiting_exit_ma_stack = False
                    if ma_ready and bullish_stack:
                        pending_entry = i
                        awaiting_entry_ma_stack = False
                    else:
                        awaiting_entry_ma_stack = True
                else:
                    awaiting_exit_ma_stack = False
                last_ha_color = "green"
            elif m_color == "red":
                if last_ha_color == "green":
                    awaiting_entry_ma_stack = False
                    if open_cohorts:
                        if ma_ready and bearish_stack:
                            for cohort in open_cohorts:
                                cohort.pending_exit = True
                            awaiting_exit_ma_stack = False
                        else:
                            awaiting_exit_ma_stack = True
                else:
                    awaiting_entry_ma_stack = False
                last_ha_color = "red"

        if ma_ready:
            if awaiting_entry_ma_stack and bullish_stack:
                pending_entry = i
                awaiting_entry_ma_stack = False
            if awaiting_exit_ma_stack and open_cohorts and bearish_stack:
                for cohort in open_cohorts:
                    cohort.pending_exit = True
                awaiting_exit_ma_stack = False

        for cohort in open_cohorts:
            if not cohort.pending_exit and (i - cohort.entry_bar_index) >= p.time_stop_bars:
                cohort.pending_time_stop = True

    records: list[RecentEntryRecord] = []
    for cohort in tracked:
        age = _days_between(ref_date, cohort.entry_date)
        if age < 0 or age > lookback_days:
            continue
        basis = cohort.exit_price if cohort.exit_price is not None else last_close
        ret = (basis / cohort.entry_price - 1.0) * 100.0
        if not (math.isfinite(ret) and math.isfinite(cohort.entry_price)):
            continue
        records.append(
            RecentEntryRecord(
                strategy_id=STRATEGY_ID_HA_MA_1M,
                entry_kind="executed",
                signal_date=cohort.signal_date,
                entry_date=cohort.entry_date,
                entry_price=cohort.entry_price,
                current_price=last_close,
                return_since_entry_pct=ret,
                trade_status=cohort.status,
                exit_date=cohort.exit_date,
                exit_price=cohort.exit_price,
                z_score=None,
                norm_value=None,
                last_closed_date=last_iso,
                age_calendar_days=age,
            )
        )

    if pending_entry is not None:
        staleness = _days_between(ref_date, last_iso)
        if 0 <= staleness <= max_signal_staleness_days:
            sig_iso = isos[pending_entry]
            records.append(
                RecentEntryRecord(
                    strategy_id=STRATEGY_ID_HA_MA_1M,
                    entry_kind="signal",
                    signal_date=sig_iso,
                    entry_date=None,
                    entry_price=None,
                    current_price=last_close,
                    return_since_entry_pct=None,
                    trade_status="signal_pending",
                    exit_date=None,
                    exit_price=None,
                    z_score=None,
                    norm_value=None,
                    last_closed_date=last_iso,
                    age_calendar_days=max(0, _days_between(ref_date, sig_iso)),
                )
            )
    return records
