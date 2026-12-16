from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from statistics import median
from typing import Literal

from app.instruments import AssetClass
from app.models import Candle, CandleFlag

_DAY_SECONDS = 86_400
_CANONICAL_FLAG_ORDER: tuple[CandleFlag, ...] = ("synthetic_ohlc", "roll_suspect")
_ROLL_LOOKBACK_BARS = 20
_ROLL_FLOOR_RETURN = 0.004
_ROLL_RELATIVE_GAP_MIN = 0.015
_ROLL_RELATIVE_MULTIPLIER = 3.0
_ROLL_ABSOLUTE_GAP_MIN = 0.03


def canonical_flags(flags: Iterable[CandleFlag]) -> list[CandleFlag]:
    """Return deduplicated flags in canonical order."""
    seen = set(flags)
    if not seen:
        return []
    return [flag for flag in _CANONICAL_FLAG_ORDER if flag in seen]


def annotate_daily_candles(
    candles: Sequence[Candle],
    *,
    asset_class: AssetClass,
) -> list[Candle]:
    """Attach deterministic bar-quality flags (`synthetic_ohlc`, `roll_suspect`) to 1D bars."""
    if not candles:
        return []

    annotated: list[Candle] = []
    trailing_returns: deque[float] = deque(maxlen=_ROLL_LOOKBACK_BARS)
    prev_close: float | None = None

    for candle in candles:
        flags: set[CandleFlag] = set()
        if "synthetic_ohlc" in candle.flags or (
            candle.open == candle.high == candle.low == candle.close
        ):
            flags.add("synthetic_ohlc")

        if asset_class == "continuous_futures" and prev_close is not None and prev_close > 0:
            open_gap = abs(candle.open - prev_close) / prev_close
            med_ret = median(trailing_returns) if trailing_returns else _ROLL_FLOOR_RETURN
            baseline = max(_ROLL_FLOOR_RETURN, med_ret)
            if (
                open_gap >= _ROLL_RELATIVE_GAP_MIN
                and open_gap >= _ROLL_RELATIVE_MULTIPLIER * baseline
            ) or open_gap >= _ROLL_ABSOLUTE_GAP_MIN:
                flags.add("roll_suspect")

        if prev_close is not None and prev_close > 0 and candle.close > 0:
            trailing_returns.append(abs(candle.close - prev_close) / prev_close)
        if candle.close > 0:
            prev_close = candle.close

        next_flags = canonical_flags(flags)
        if next_flags == candle.flags:
            annotated.append(candle)
        else:
            annotated.append(candle.model_copy(update={"flags": next_flags}))

    return annotated


def prune_unclosed_existing_candles(
    existing: Sequence[Candle],
    fetched: Sequence[Candle],
    *,
    today_utc_epoch: int,
    trading_days_per_week: Literal[5, 7],
) -> list[Candle]:
    """Drop stale unclosed bars carried over from prior snapshots after provider filtering."""
    if not existing:
        return []

    max_fetched_time = fetched[-1].time if fetched else None
    pruned: list[Candle] = []
    for candle in existing:
        if trading_days_per_week == 7 and candle.time >= today_utc_epoch:
            continue
        if max_fetched_time is not None and candle.time > max_fetched_time:
            continue
        pruned.append(candle)
    return pruned


def detect_tail_continuity_gap(
    existing: Sequence[Candle],
    incoming: Sequence[Candle],
    *,
    trading_days_per_week: Literal[5, 7],
) -> tuple[bool, int]:
    """Check stitch boundary and incremental tail for abnormal multi-day gaps."""
    if not existing or not incoming:
        return False, 0

    # Allow 12-day gaps on 5d/wk markets so multi-day Asian exchange holidays
    # (e.g., China Lunar New Year / National Day Golden Week) do not trigger false backfills.
    max_gap_days = 2 if trading_days_per_week == 7 else 12
    last_existing_time = existing[-1].time
    max_observed_days = 0

    for candle in incoming:
        if candle.time > last_existing_time:
            stitch_days = (candle.time - last_existing_time) // _DAY_SECONDS
            max_observed_days = max(max_observed_days, stitch_days)
            break

    for idx in range(1, len(incoming)):
        step_days = (incoming[idx].time - incoming[idx - 1].time) // _DAY_SECONDS
        max_observed_days = max(max_observed_days, step_days)

    return max_observed_days > max_gap_days, max_observed_days


def detect_split_adjustment_mismatch(
    existing: Sequence[Candle],
    incoming: Sequence[Candle],
    *,
    rel_threshold: float = 0.01,
) -> bool:
    """Detect retroactive split/reverse-split rescaling across overlapping settled bars."""
    if len(existing) < 2 or len(incoming) < 2:
        return False

    existing_by_time = {c.time: c.close for c in existing[:-1] if c.close > 0}
    for candle in incoming[:-1]:
        prev_close = existing_by_time.get(candle.time)
        if prev_close is None or prev_close <= 0 or candle.close <= 0:
            continue
        rel_diff = abs(candle.close - prev_close) / prev_close
        if rel_diff > rel_threshold:
            return True
    return False
