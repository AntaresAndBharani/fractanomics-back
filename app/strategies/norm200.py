from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Protocol


class CandleLike(Protocol):
    """Minimal OHLC bar protocol satisfied by both Pydantic Candle and FastCandle."""

    @property
    def time(self) -> int: ...

    @property
    def open(self) -> float: ...

    @property
    def high(self) -> float: ...

    @property
    def low(self) -> float: ...

    @property
    def close(self) -> float: ...


DAY_SECONDS = 86_400
CALENDAR_DAYS_PER_YEAR = 365.25
NORM_PERIOD = 200
MIN_STD_DEV_WARMUP = 20
MA_SPEED_AVG_PERIOD = 20
ZERO_STD_EPSILON = 1e-7
MIN_XIRR_SPAN_DAYS = 365


def floor_utc_day(epoch_seconds: int) -> int:
    """Return UTC midnight epoch timestamp (handles negative pre-1970 epochs)."""
    return (epoch_seconds // DAY_SECONDS) * DAY_SECONDS


def epoch_to_iso_date(epoch_seconds: int) -> str:
    """Convert UTC epoch seconds (including pre-1970 negative epochs) to YYYY-MM-DD."""
    return datetime.fromtimestamp(epoch_seconds, tz=UTC).date().isoformat()


def iso_date_to_epoch(iso: str) -> int:
    """Parse strict YYYY-MM-DD calendar date into UTC midnight epoch seconds."""
    cleaned = iso.strip()
    if len(cleaned) != 10 or cleaned[4] != "-" or cleaned[7] != "-":
        raise ValueError(f"Invalid ISO date '{iso}'.")
    parsed = date.fromisoformat(cleaned)
    return int(datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC).timestamp())


@dataclass(frozen=True, slots=True)
class Norm200Params:
    """Parameters matching frontend Norm200 ±1σ mean-reversion strategy defaults."""

    allocation: float = 100.0
    fee_pct: float = 0.0
    sl_pct: float = 50.0
    time_stop_bars: int = 252
    re_arm_depth: float = 1.5

    def sanitized(self) -> Norm200Params:
        def _clamp(value: float, lo: float, hi: float) -> float:
            if not math.isfinite(value):
                return lo
            return min(hi, max(lo, value))

        return Norm200Params(
            allocation=round(_clamp(self.allocation, 10.0, 10_000_000.0), 2),
            fee_pct=round(_clamp(self.fee_pct, 0.0, 5.0), 4),
            sl_pct=round(_clamp(self.sl_pct, 1.0, 99.0), 2),
            time_stop_bars=round(_clamp(float(self.time_stop_bars), 5.0, 2500.0)),
            re_arm_depth=round(_clamp(self.re_arm_depth, 1.0, 4.0), 2),
        )


@dataclass(frozen=True, slots=True)
class RollingLogStat:
    """Rolling log-space mean/std/z-score for a single bar."""

    time: int
    value: float
    mean_ln: float
    std_ln: float
    z_score: float
    window_size: int


@dataclass(frozen=True, slots=True)
class PreparedNorm200Series:
    """Precomputed closed-bar Norm200 ±1σ + MA Speed200 Avg20 series for a symbol."""

    times: list[int]
    isos: list[str]
    opens: list[float]
    highs: list[float]
    lows: list[float]
    closes: list[float]
    norm_stats_by_time: dict[int, RollingLogStat]
    speed200_by_time: dict[int, float]
    speed200_avg20_by_time: dict[int, float]
    earliest_ready_index: int | None
    last_bar_iso: str | None
    last_close: float | None
    has_sufficient_indicators: bool


@dataclass(frozen=True, slots=True)
class BuyHoldHorizonAssetResult:
    """Compact per-symbol Buy & Hold Profit result for a single horizon."""

    eligible: bool
    effective_start_date: str | None
    end_date: str | None
    first_entry_date: str | None
    entry_count: int
    capital_deployed: float
    entry_fees: float
    current_value: float
    bh_profit: float
    cashflows_by_date: dict[str, float] = field(default_factory=dict)
    start_year_end_date: str | None = None
    start_year_entry_count: int = 0
    start_year_capital_deployed: float = 0.0
    start_year_entry_fees: float = 0.0
    start_year_current_value: float = 0.0
    start_year_bh_profit: float = 0.0


@dataclass(slots=True)
class _PendingSignal:
    signal_bar_index: int
    z_score: float
    norm_value: float


@dataclass(slots=True)
class _AwaitingSpeed:
    cross_bar_index: int
    touched_upper_1s: bool = False


@dataclass(slots=True)
class _AwaitingExitSpeed:
    cross_bar_index: int
    touched_lower_1s: bool = False


@dataclass(slots=True)
class _OpenCohort:
    entry_bar_index: int
    entry_price: float
    active_stop_price: float
    pending_exit: bool = False
    pending_time_stop: bool = False


def calculate_index_normalization(
    candles: Sequence[CandleLike],
    period: int = NORM_PERIOD,
) -> list[tuple[int, float]]:
    """Port of frontend calculateIndexNormalization: ohlc4 / SMA(ohlc4, period)."""
    n = len(candles)
    if period <= 0 or n < period:
        return []
    ohlc4 = [0.0] * n
    prefix = [0.0] * (n + 1)
    for i, c in enumerate(candles):
        avg_price = (c.open + c.high + c.low + c.close) / 4.0
        ohlc4[i] = avg_price
        prefix[i + 1] = prefix[i] + avg_price
    out: list[tuple[int, float]] = []
    for i in range(period - 1, n):
        sma = (prefix[i + 1] - prefix[i + 1 - period]) / period
        if sma > 0.0 and math.isfinite(sma):
            ratio = ohlc4[i] / sma
            if math.isfinite(ratio):
                out.append((candles[i].time, ratio))
    return out


def compute_rolling_log_stats(
    ratio_points: Sequence[tuple[int, float]],
    period: int = NORM_PERIOD,
    min_warmup: int = MIN_STD_DEV_WARMUP,
) -> dict[int, RollingLogStat]:
    """Port of frontend computeRollingLogStats (population variance in log space)."""
    if period <= 0 or min_warmup <= 0 or not ratio_points:
        return {}
    valid: list[tuple[int, float]] = []
    for t, val in ratio_points:
        if val > 0.0 and math.isfinite(val):
            valid.append((t, val))
    n = len(valid)
    if n < min_warmup:
        return {}

    logs = [0.0] * n
    prefix_x = [0.0] * (n + 1)
    prefix_x2 = [0.0] * (n + 1)
    for i, (_, val) in enumerate(valid):
        x = math.log(val)
        logs[i] = x
        prefix_x[i + 1] = prefix_x[i] + x
        prefix_x2[i + 1] = prefix_x2[i] + x * x

    by_time: dict[int, RollingLogStat] = {}
    for i in range(n):
        window_start = max(0, i + 1 - period)
        window_size = i + 1 - window_start
        if window_size < min_warmup:
            continue
        mean_ln = (prefix_x[i + 1] - prefix_x[window_start]) / window_size
        mean_sq = (prefix_x2[i + 1] - prefix_x2[window_start]) / window_size
        variance = max(0.0, mean_sq - mean_ln * mean_ln)
        raw_std = math.sqrt(variance)
        std_ln = 0.0 if raw_std <= ZERO_STD_EPSILON else raw_std
        z_score = (logs[i] - mean_ln) / std_ln if std_ln > 0.0 else 0.0
        t, val = valid[i]
        by_time[t] = RollingLogStat(
            time=t,
            value=val,
            mean_ln=mean_ln,
            std_ln=std_ln,
            z_score=z_score,
            window_size=window_size,
        )
    return by_time


def calculate_ma_speed(
    candles: Sequence[CandleLike],
    period: int = NORM_PERIOD,
) -> list[tuple[int, float]]:
    """Port of frontend calculateMaSpeed: SMA_ohlc4(i) - SMA_ohlc4(i - 1)."""
    n = len(candles)
    if period <= 0 or n <= period:
        return []
    prefix = [0.0] * (n + 1)
    invalid = [0] * (n + 1)
    for i, c in enumerate(candles):
        avg_price = (c.open + c.high + c.low + c.close) / 4.0
        if math.isfinite(avg_price):
            prefix[i + 1] = prefix[i] + avg_price
            invalid[i + 1] = invalid[i]
        else:
            prefix[i + 1] = prefix[i]
            invalid[i + 1] = invalid[i] + 1

    out: list[tuple[int, float]] = []
    for i in range(period, n):
        if invalid[i + 1] - invalid[i - period] != 0:
            continue
        prev_sma = (prefix[i] - prefix[i - period]) / period
        curr_sma = (prefix[i + 1] - prefix[i + 1 - period]) / period
        raw = curr_sma - prev_sma
        if math.isfinite(raw):
            out.append((candles[i].time, 0.0 if raw == 0.0 else raw))
    return out


def calculate_line_sma(
    points: Sequence[tuple[int, float]],
    period: int = MA_SPEED_AVG_PERIOD,
) -> list[tuple[int, float]]:
    """Port of frontend calculateLineSMA."""
    n = len(points)
    if period <= 0 or n < period:
        return []
    prefix = [0.0] * (n + 1)
    invalid = [0] * (n + 1)
    for i, (_, v) in enumerate(points):
        if math.isfinite(v):
            prefix[i + 1] = prefix[i] + v
            invalid[i + 1] = invalid[i]
        else:
            prefix[i + 1] = prefix[i]
            invalid[i + 1] = invalid[i] + 1
    out: list[tuple[int, float]] = []
    for i in range(period - 1, n):
        if invalid[i + 1] - invalid[i + 1 - period] != 0:
            continue
        val = (prefix[i + 1] - prefix[i + 1 - period]) / period
        if math.isfinite(val):
            out.append((points[i][0], val))
    return out


def prepare_norm200_series(
    candles: Sequence[CandleLike],
    *,
    now_epoch_seconds: int,
) -> PreparedNorm200Series:
    """Filter to closed daily bars and precompute Norm200 ±1σ and MA Speed200 Avg20."""
    today_midnight = floor_utc_day(now_epoch_seconds)
    closed = [c for c in candles if floor_utc_day(c.time) < today_midnight]

    times = [c.time for c in closed]
    isos = [epoch_to_iso_date(c.time) for c in closed]
    opens = [c.open for c in closed]
    highs = [c.high for c in closed]
    lows = [c.low for c in closed]
    closes = [c.close for c in closed]

    norm_series = calculate_index_normalization(closed, NORM_PERIOD)
    norm_stats = compute_rolling_log_stats(norm_series, NORM_PERIOD, MIN_STD_DEV_WARMUP)
    speed_series = calculate_ma_speed(closed, NORM_PERIOD)
    speed_by_time = dict(speed_series)
    speed_avg_series = calculate_line_sma(speed_series, MA_SPEED_AVG_PERIOD)
    speed_avg_by_time = dict(speed_avg_series)

    has_sufficient = (
        len(closed) >= NORM_PERIOD and len(norm_stats) >= 2 and len(speed_avg_series) > 0
    )

    earliest_ready_index: int | None = None
    if has_sufficient:
        for i, t in enumerate(times):
            if t in norm_stats and t in speed_by_time and t in speed_avg_by_time:
                earliest_ready_index = i
                break

    return PreparedNorm200Series(
        times=times,
        isos=isos,
        opens=opens,
        highs=highs,
        lows=lows,
        closes=closes,
        norm_stats_by_time=norm_stats,
        speed200_by_time=speed_by_time,
        speed200_avg20_by_time=speed_avg_by_time,
        earliest_ready_index=earliest_ready_index,
        last_bar_iso=isos[-1] if isos else None,
        last_close=closes[-1] if closes else None,
        has_sufficient_indicators=has_sufficient,
    )


def simulate_buy_hold_horizon(
    prepared: PreparedNorm200Series,
    raw_params: Norm200Params,
    requested_start_date: str,
    *,
    strict_pre_start_gate: bool = True,
) -> BuyHoldHorizonAssetResult:
    """Run exact Norm200 ±1σ state machine for a horizon start date and collect B&H Profit lots."""
    n = len(prepared.times)
    if (
        n == 0
        or not prepared.has_sufficient_indicators
        or prepared.earliest_ready_index is None
        or prepared.last_close is None
        or not math.isfinite(prepared.last_close)
        or prepared.last_close <= 0.0
    ):
        return BuyHoldHorizonAssetResult(
            eligible=False,
            effective_start_date=None,
            end_date=None,
            first_entry_date=None,
            entry_count=0,
            capital_deployed=0.0,
            entry_fees=0.0,
            current_value=0.0,
            bh_profit=0.0,
        )

    start_epoch = iso_date_to_epoch(requested_start_date)
    start_year = int(requested_start_date[:4])
    next_year_epoch = iso_date_to_epoch(f"{start_year + 1}-01-01")
    # Locate first closed bar >= requested_start_date.
    first_bar_idx: int | None = None
    for idx, bar_time in enumerate(prepared.times):
        if bar_time >= start_epoch:
            first_bar_idx = idx
            break

    if first_bar_idx is None:
        return BuyHoldHorizonAssetResult(
            eligible=False,
            effective_start_date=None,
            end_date=None,
            first_entry_date=None,
            entry_count=0,
            capital_deployed=0.0,
            entry_fees=0.0,
            current_value=0.0,
            bh_profit=0.0,
        )

    if strict_pre_start_gate and prepared.earliest_ready_index > first_bar_idx:
        return BuyHoldHorizonAssetResult(
            eligible=False,
            effective_start_date=None,
            end_date=None,
            first_entry_date=None,
            entry_count=0,
            capital_deployed=0.0,
            entry_fees=0.0,
            current_value=0.0,
            bh_profit=0.0,
        )

    params = raw_params.sanitized()
    fee_rate = params.fee_pct / 100.0
    sl_multiplier = 1.0 - params.sl_pct / 100.0
    allocation = params.allocation

    times = prepared.times
    isos = prepared.isos
    opens = prepared.opens
    lows = prepared.lows
    closes = prepared.closes
    norm_stats = prepared.norm_stats_by_time
    speed_by_time = prepared.speed200_by_time
    speed_avg_by_time = prepared.speed200_avg20_by_time

    armed = True
    awaiting_speed: _AwaitingSpeed | None = None
    awaiting_exit_speed: _AwaitingExitSpeed | None = None
    pending_entry: _PendingSignal | None = None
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

        # 2b. Pending Mirror Exit (+1σ cross-down + Speed200 < Avg20) from bar i - 1
        if open_cohorts:
            for idx in range(len(open_cohorts) - 1, -1, -1):
                if open_cohorts[idx].pending_exit:
                    open_cohorts.pop(idx)

        # 2c. Pending Entry from bar i - 1 (filled at bar.open)
        if not open_cohorts:
            awaiting_exit_speed = None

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

            # Immediate entry-bar intrabar SL check: if hit, cohort closes on entry bar.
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

        # 3. End-of-bar signal evaluation
        if in_window and i > 0:
            prev_stat = norm_stats.get(times[i - 1])
            curr_stat = norm_stats.get(bar_time)
            curr_speed = speed_by_time.get(bar_time)
            curr_speed_avg = speed_avg_by_time.get(bar_time)
            has_finite_speed = (
                curr_speed is not None
                and curr_speed_avg is not None
                and math.isfinite(curr_speed)
                and math.isfinite(curr_speed_avg)
            )
            speed_over_avg = (
                has_finite_speed
                and curr_speed is not None
                and curr_speed_avg is not None
                and curr_speed > curr_speed_avg
            )
            speed_under_avg = (
                has_finite_speed
                and curr_speed is not None
                and curr_speed_avg is not None
                and curr_speed < curr_speed_avg
            )

            if not open_cohorts:
                awaiting_exit_speed = None

            if curr_stat is not None:
                if not armed and curr_stat.z_score < -params.re_arm_depth:
                    armed = True

                if awaiting_speed is not None:
                    if not armed:
                        awaiting_speed = None
                    elif curr_stat.z_score < -1.0:
                        awaiting_speed = None
                    elif awaiting_speed.touched_upper_1s and curr_stat.z_score < 1.0:
                        awaiting_speed = None
                    else:
                        if curr_stat.z_score >= 1.0:
                            awaiting_speed.touched_upper_1s = True
                        if speed_over_avg:
                            pending_entry = _PendingSignal(
                                signal_bar_index=i,
                                z_score=curr_stat.z_score,
                                norm_value=curr_stat.value,
                            )
                            awaiting_speed = None
                            armed = False

                if awaiting_exit_speed is not None:
                    if not open_cohorts:
                        awaiting_exit_speed = None
                    elif curr_stat.z_score > 1.0:
                        awaiting_exit_speed = None
                    elif awaiting_exit_speed.touched_lower_1s and curr_stat.z_score > -1.0:
                        awaiting_exit_speed = None
                    else:
                        if curr_stat.z_score <= -1.0:
                            awaiting_exit_speed.touched_lower_1s = True
                        if speed_under_avg:
                            for cohort in open_cohorts:
                                cohort.pending_exit = True
                            awaiting_exit_speed = None

                if prev_stat is not None:
                    if prev_stat.z_score < -1.0 and curr_stat.z_score >= -1.0 and armed:
                        if speed_over_avg:
                            pending_entry = _PendingSignal(
                                signal_bar_index=i,
                                z_score=curr_stat.z_score,
                                norm_value=curr_stat.value,
                            )
                            awaiting_speed = None
                            armed = False
                        else:
                            awaiting_speed = _AwaitingSpeed(
                                cross_bar_index=i,
                                touched_upper_1s=curr_stat.z_score >= 1.0,
                            )

                    if prev_stat.z_score > 1.0 and curr_stat.z_score <= 1.0 and open_cohorts:
                        if speed_under_avg:
                            for cohort in open_cohorts:
                                cohort.pending_exit = True
                            awaiting_exit_speed = None
                        else:
                            awaiting_exit_speed = _AwaitingExitSpeed(
                                cross_bar_index=i,
                                touched_lower_1s=curr_stat.z_score <= -1.0,
                            )

            # Time-stop check on open cohorts not already triggering mirror exit
            for cohort in open_cohorts:
                if (
                    not cohort.pending_exit
                    and (i - cohort.entry_bar_index) >= params.time_stop_bars
                ):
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


def solve_xirr_pct_brent(
    cashflows_by_date: Mapping[str, float],
    *,
    min_span_days: int = MIN_XIRR_SPAN_DAYS,
) -> float | None:
    """Solve annualized XIRR (%) from date-bucketed cashflows using Brent's method."""
    nonzero = [
        (d, amt) for d, amt in cashflows_by_date.items() if amt != 0.0 and math.isfinite(amt)
    ]
    if len(nonzero) < 2:
        return None
    has_pos = any(amt > 0.0 for _, amt in nonzero)
    has_neg = any(amt < 0.0 for _, amt in nonzero)
    if not has_pos or not has_neg:
        return None

    dated = sorted((iso_date_to_epoch(d), amt) for d, amt in nonzero)
    t0 = dated[0][0]
    t_end = dated[-1][0]
    span_days = (t_end - t0) // DAY_SECONDS
    if span_days < min_span_days:
        return None

    denom = float(DAY_SECONDS) * CALENDAR_DAYS_PER_YEAR
    series = [((epoch - t0) / denom, amt) for epoch, amt in dated]

    def npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 0.0:
            return math.nan
        total = 0.0
        for years, amt in series:
            try:
                term = amt / math.pow(base, years)
            except (OverflowError, ZeroDivisionError):
                return math.nan
            if not math.isfinite(term):
                return math.nan
            total += term
        return total

    low = -0.9999
    high = 100.0
    f_low = npv(low)
    f_high = npv(high)
    if not math.isfinite(f_low):
        # Step slightly above -0.9999 if very long spans overflow pow(1e-4, years)
        for fallback_low in (-0.999, -0.99, -0.95):
            cand = npv(fallback_low)
            if math.isfinite(cand):
                low = fallback_low
                f_low = cand
                break
    if not math.isfinite(f_low):
        return None
    if abs(f_low) < 1e-7:
        return low * 100.0

    if not math.isfinite(f_high) or f_low * f_high > 0.0:
        found = False
        for upper in (200.0, 500.0, 1000.0):
            f_cand = npv(upper)
            if math.isfinite(f_cand):
                if abs(f_cand) < 1e-7:
                    return upper * 100.0
                if f_low * f_cand <= 0.0:
                    high = upper
                    f_high = f_cand
                    found = True
                    break
        if not found:
            return None

    # Brent's method on [low, high]
    a, b = low, high
    fa, fb = f_low, f_high
    c, fc = a, fa
    d = b - a
    e = d
    eps = 2.220446049250313e-16
    tol = 1e-10

    for _ in range(150):
        if fb == 0.0 or abs(fb) < 1e-7:
            return b * 100.0
        if (fb > 0.0 and fc > 0.0) or (fb < 0.0 and fc < 0.0):
            c, fc = a, fa
            d = b - a
            e = d
        if abs(fc) < abs(fb):
            a, b, c = b, c, b
            fa, fb, fc = fb, fc, fb
        tol1 = 2.0 * eps * abs(b) + 0.5 * tol
        xm = 0.5 * (c - b)
        if abs(xm) <= tol1 or abs(fb) < 1e-7:
            return b * 100.0
        if abs(e) >= tol1 and abs(fa) > abs(fb):
            s = fb / fa
            if a == c:
                p = 2.0 * xm * s
                q = 1.0 - s
            else:
                q_ratio = fa / fc
                r_ratio = fb / fc
                p = s * (2.0 * xm * q_ratio * (q_ratio - r_ratio) - (b - a) * (r_ratio - 1.0))
                q = (q_ratio - 1.0) * (r_ratio - 1.0) * (s - 1.0)
            if p > 0.0:
                q = -q
            p = abs(p)
            cond1 = 2.0 * p < min(3.0 * xm * q - abs(tol1 * q), abs(e * q))
            if cond1 and q != 0.0:
                e = d
                d = p / q
            else:
                d = xm
                e = d
        else:
            d = xm
            e = d
        a, fa = b, fb
        if abs(d) > tol1:
            b += d
        else:
            b += tol1 if xm > 0.0 else -tol1
        fb = npv(b)
        if not math.isfinite(fb):
            return None

    return b * 100.0 if math.isfinite(b) and abs(fb) < 1e-4 else None


RECENT_ENTRY_LOOKBACK_DAYS = 14
RECENT_SIGNAL_MAX_STALENESS_DAYS = 5


@dataclass(frozen=True, slots=True)
class RecentEntryRecord:
    """A recent executed entry or pending next-open entry signal for one symbol."""

    strategy_id: str
    entry_kind: str  # "signal" | "executed"
    signal_date: str
    entry_date: str | None
    entry_price: float | None
    current_price: float
    return_since_entry_pct: float | None
    trade_status: str  # signal_pending | open | closed_tp | closed_sl | closed_time_stop
    exit_date: str | None
    exit_price: float | None
    z_score: float
    norm_value: float
    last_closed_date: str
    age_calendar_days: int


@dataclass(slots=True)
class _TrackedEntry:
    signal_date: str
    entry_date: str
    entry_price: float
    z_score: float
    norm_value: float
    entry_bar_index: int
    active_stop_price: float
    pending_exit: bool = False
    pending_time_stop: bool = False
    status: str = "open"
    exit_date: str | None = None
    exit_price: float | None = None


def _days_between(later_iso: str, earlier_iso: str) -> int:
    return (iso_date_to_epoch(later_iso) - iso_date_to_epoch(earlier_iso)) // DAY_SECONDS


def extract_recent_entries_norm200(
    candles: Sequence[CandleLike],
    params: Norm200Params | None = None,
    *,
    as_of_date: str | None = None,
    lookback_days: int = RECENT_ENTRY_LOOKBACK_DAYS,
    max_signal_staleness_days: int = RECENT_SIGNAL_MAX_STALENESS_DAYS,
    now_epoch_seconds: int | None = None,
) -> list[RecentEntryRecord]:
    """Return recent executed entries and the pending next-open signal (if any).

    Runs the same Norm200 ±1σ state machine as ``simulate_buy_hold_horizon`` over the
    supplied bars (no start-date truncation) so armed / awaiting-speed state matches the
    full-history simulation when given full history. The recent-entries scan feeds a
    ~``DEFAULT_TAIL_SCAN_MAX_BYTES`` tail slice (multi-year, well past indicator warmup), so
    state carried from before that window is not replayed. Entries within ``lookback_days``
    of ``as_of_date`` are kept.
    """
    if now_epoch_seconds is None:
        now_epoch_seconds = int(datetime.now(UTC).timestamp())
    prepared = prepare_norm200_series(candles, now_epoch_seconds=now_epoch_seconds)
    n = len(prepared.times)
    if (
        n == 0
        or not prepared.has_sufficient_indicators
        or prepared.earliest_ready_index is None
        or prepared.last_close is None
        or prepared.last_bar_iso is None
        or not math.isfinite(prepared.last_close)
        or prepared.last_close <= 0.0
    ):
        return []

    p = (params or Norm200Params()).sanitized()
    sl_multiplier = 1.0 - p.sl_pct / 100.0
    times = prepared.times
    isos = prepared.isos
    opens = prepared.opens
    lows = prepared.lows
    norm_stats = prepared.norm_stats_by_time
    speed_by_time = prepared.speed200_by_time
    speed_avg_by_time = prepared.speed200_avg20_by_time
    last_iso = prepared.last_bar_iso
    last_close = prepared.last_close
    ref_date = as_of_date or last_iso

    armed = True
    awaiting_speed: _AwaitingSpeed | None = None
    awaiting_exit_speed: _AwaitingExitSpeed | None = None
    pending_entry: _PendingSignal | None = None
    open_cohorts: list[_TrackedEntry] = []
    tracked: list[_TrackedEntry] = []

    def _close(cohort: _TrackedEntry, status: str, iso: str, price: float) -> None:
        cohort.status = status
        cohort.exit_date = iso
        cohort.exit_price = price

    for i in range(n):
        bar_time = times[i]
        bar_open = opens[i]
        bar_low = lows[i]

        for idx in range(len(open_cohorts) - 1, -1, -1):
            if bar_low <= open_cohorts[idx].active_stop_price:
                _close(open_cohorts[idx], "closed_sl", isos[i], open_cohorts[idx].active_stop_price)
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
            awaiting_exit_speed = None

        entry_sig = pending_entry
        pending_entry = None
        if entry_sig is not None and bar_open > 0.0:
            entry_price = bar_open
            initial_stop = entry_price * sl_multiplier
            cohort = _TrackedEntry(
                signal_date=isos[entry_sig.signal_bar_index],
                entry_date=isos[i],
                entry_price=entry_price,
                z_score=entry_sig.z_score,
                norm_value=entry_sig.norm_value,
                entry_bar_index=i,
                active_stop_price=initial_stop,
            )
            tracked.append(cohort)
            if bar_low > initial_stop:
                open_cohorts.append(cohort)
            else:
                _close(cohort, "closed_sl", isos[i], initial_stop)

        if i > 0:
            prev_stat = norm_stats.get(times[i - 1])
            curr_stat = norm_stats.get(bar_time)
            curr_speed = speed_by_time.get(bar_time)
            curr_speed_avg = speed_avg_by_time.get(bar_time)
            has_finite_speed = (
                curr_speed is not None
                and curr_speed_avg is not None
                and math.isfinite(curr_speed)
                and math.isfinite(curr_speed_avg)
            )
            speed_over_avg = (
                has_finite_speed
                and curr_speed is not None
                and curr_speed_avg is not None
                and curr_speed > curr_speed_avg
            )
            speed_under_avg = (
                has_finite_speed
                and curr_speed is not None
                and curr_speed_avg is not None
                and curr_speed < curr_speed_avg
            )

            if curr_stat is not None:
                if not armed and curr_stat.z_score < -p.re_arm_depth:
                    armed = True

                if awaiting_speed is not None:
                    if not armed:
                        awaiting_speed = None
                    elif curr_stat.z_score < -1.0:
                        awaiting_speed = None
                    elif awaiting_speed.touched_upper_1s and curr_stat.z_score < 1.0:
                        awaiting_speed = None
                    else:
                        if curr_stat.z_score >= 1.0:
                            awaiting_speed.touched_upper_1s = True
                        if speed_over_avg:
                            pending_entry = _PendingSignal(
                                signal_bar_index=i,
                                z_score=curr_stat.z_score,
                                norm_value=curr_stat.value,
                            )
                            awaiting_speed = None
                            armed = False

                if awaiting_exit_speed is not None:
                    if not open_cohorts:
                        awaiting_exit_speed = None
                    elif curr_stat.z_score > 1.0:
                        awaiting_exit_speed = None
                    elif awaiting_exit_speed.touched_lower_1s and curr_stat.z_score > -1.0:
                        awaiting_exit_speed = None
                    else:
                        if curr_stat.z_score <= -1.0:
                            awaiting_exit_speed.touched_lower_1s = True
                        if speed_under_avg:
                            for cohort in open_cohorts:
                                cohort.pending_exit = True
                            awaiting_exit_speed = None

                if prev_stat is not None:
                    if prev_stat.z_score < -1.0 and curr_stat.z_score >= -1.0 and armed:
                        if speed_over_avg:
                            pending_entry = _PendingSignal(
                                signal_bar_index=i,
                                z_score=curr_stat.z_score,
                                norm_value=curr_stat.value,
                            )
                            awaiting_speed = None
                            armed = False
                        else:
                            awaiting_speed = _AwaitingSpeed(
                                cross_bar_index=i,
                                touched_upper_1s=curr_stat.z_score >= 1.0,
                            )

                    if prev_stat.z_score > 1.0 and curr_stat.z_score <= 1.0 and open_cohorts:
                        if speed_under_avg:
                            for cohort in open_cohorts:
                                cohort.pending_exit = True
                            awaiting_exit_speed = None
                        else:
                            awaiting_exit_speed = _AwaitingExitSpeed(
                                cross_bar_index=i,
                                touched_lower_1s=curr_stat.z_score <= -1.0,
                            )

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
        if not (
            math.isfinite(ret)
            and math.isfinite(cohort.entry_price)
            and math.isfinite(cohort.z_score)
            and math.isfinite(cohort.norm_value)
        ):
            continue
        records.append(
            RecentEntryRecord(
                strategy_id="norm200_1s",
                entry_kind="executed",
                signal_date=cohort.signal_date,
                entry_date=cohort.entry_date,
                entry_price=cohort.entry_price,
                current_price=last_close,
                return_since_entry_pct=ret,
                trade_status=cohort.status,
                exit_date=cohort.exit_date,
                exit_price=cohort.exit_price,
                z_score=cohort.z_score,
                norm_value=cohort.norm_value,
                last_closed_date=last_iso,
                age_calendar_days=age,
            )
        )

    if pending_entry is not None:
        staleness = _days_between(ref_date, last_iso)
        if (
            0 <= staleness <= max_signal_staleness_days
            and math.isfinite(pending_entry.z_score)
            and math.isfinite(pending_entry.norm_value)
        ):
            records.append(
                RecentEntryRecord(
                    strategy_id="norm200_1s",
                    entry_kind="signal",
                    signal_date=isos[pending_entry.signal_bar_index],
                    entry_date=None,
                    entry_price=None,
                    current_price=last_close,
                    return_since_entry_pct=None,
                    trade_status="signal_pending",
                    exit_date=None,
                    exit_price=None,
                    z_score=pending_entry.z_score,
                    norm_value=pending_entry.norm_value,
                    last_closed_date=last_iso,
                    age_calendar_days=max(
                        0, _days_between(ref_date, isos[pending_entry.signal_bar_index])
                    ),
                )
            )
    return records
