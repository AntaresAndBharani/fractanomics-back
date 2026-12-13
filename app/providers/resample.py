from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

from app.models import Candle, Interval
from app.providers.quality import canonical_flags

_DAY_SECONDS = 86400
_EPOCH_DATE = date(1970, 1, 1)
# 1970-01-05 is a Monday; used as fixed UTC anchor for 2W Monday-aligned blocks.
_MONDAY_ANCHOR = date(1970, 1, 5)


def floor_utc_day(epoch_seconds: int) -> int:
    """Normalize an epoch-second timestamp (including negative pre-1970) to UTC midnight."""
    return (epoch_seconds // _DAY_SECONDS) * _DAY_SECONDS


def epoch_to_utc_date(epoch_seconds: int) -> date:
    """Convert UTC epoch seconds (including negative pre-1970) to a calendar date safely."""
    return _EPOCH_DATE + timedelta(days=epoch_seconds // _DAY_SECONDS)


def utc_date_to_epoch(day: date) -> int:
    """Convert a calendar date to UTC midnight epoch seconds safely across all OSes."""
    return (day - _EPOCH_DATE).days * _DAY_SECONDS


def normalize_daily_candles(candles: Sequence[Candle]) -> list[Candle]:
    """Normalize daily candles to UTC midnight timestamps, deduplicating by date ascending."""
    if not candles:
        return []

    deduped: dict[int, Candle] = {}
    for candle in sorted(candles, key=lambda c: c.time):
        day_ts = floor_utc_day(candle.time)
        deduped[day_ts] = Candle(
            time=day_ts,
            open=candle.open,
            high=candle.high,
            low=candle.low,
            close=candle.close,
            volume=candle.volume,
            flags=canonical_flags(candle.flags),
        )
    return [deduped[ts] for ts in sorted(deduped)]


def merge_daily_candles(
    existing: Sequence[Candle],
    incoming: Sequence[Candle],
) -> list[Candle]:
    """Merge existing and incoming 1D bars so incoming updates overwrite overlapping UTC dates."""
    merged: dict[int, Candle] = {c.time: c for c in normalize_daily_candles(existing)}
    for candle in normalize_daily_candles(incoming):
        merged[candle.time] = candle
    return [merged[ts] for ts in sorted(merged)]


def _bucket_start_timestamp(day_ts: int, interval: Interval) -> int:
    if interval == "1D":
        return day_ts

    d = epoch_to_utc_date(day_ts)
    if interval == "1W":
        bucket_date = d - timedelta(days=d.weekday())
    elif interval == "2W":
        days_since_anchor = (d - _MONDAY_ANCHOR).days
        bucket_date = _MONDAY_ANCHOR + timedelta(days=(days_since_anchor // 14) * 14)
    elif interval == "1M":
        bucket_date = date(d.year, d.month, 1)
    elif interval == "2M":
        start_month = ((d.month - 1) // 2) * 2 + 1
        bucket_date = date(d.year, start_month, 1)
    elif interval == "3M":
        start_month = ((d.month - 1) // 3) * 3 + 1
        bucket_date = date(d.year, start_month, 1)
    elif interval == "1Y":
        bucket_date = date(d.year, 1, 1)
    elif interval == "2Y":
        bucket_date = date(d.year - (d.year % 2), 1, 1)
    elif interval == "3Y":
        bucket_date = date(d.year - (d.year % 3), 1, 1)
    else:  # pragma: no cover - guarded by Interval Literal
        raise ValueError(f"Unsupported interval: {interval}")

    return utc_date_to_epoch(bucket_date)


def resample_daily_candles(candles: Sequence[Candle], interval: Interval) -> list[Candle]:
    """Resample 1D candles into UTC calendar-aligned buckets for 1D..3Y timeframes."""
    normalized = normalize_daily_candles(candles)
    if not normalized or interval == "1D":
        return normalized

    buckets: dict[int, list[Candle]] = {}
    for candle in normalized:
        bucket_ts = _bucket_start_timestamp(candle.time, interval)
        buckets.setdefault(bucket_ts, []).append(candle)

    aggregated: list[Candle] = []
    for bucket_ts in sorted(buckets):
        group = buckets[bucket_ts]
        aggregated.append(
            Candle(
                time=bucket_ts,
                open=group[0].open,
                high=max(item.high for item in group),
                low=min(item.low for item in group),
                close=group[-1].close,
                volume=sum(item.volume for item in group),
                flags=canonical_flags(flag for item in group for flag in item.flags),
            )
        )
    return aggregated
