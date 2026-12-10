from __future__ import annotations

from app.models import Candle


def resample_candles(candles: list[Candle], bucket_seconds: int = 14400) -> list[Candle]:
    """Aggregate ascending OHLCV candles into UTC-aligned buckets of `bucket_seconds`."""
    if bucket_seconds <= 0:
        raise ValueError("bucket_seconds must be positive")
    if not candles:
        return []

    deduped: dict[int, Candle] = {}
    for candle in sorted(candles, key=lambda c: c.time):
        deduped[candle.time] = candle

    buckets: dict[int, list[Candle]] = {}
    for candle in deduped.values():
        bucket_start = (candle.time // bucket_seconds) * bucket_seconds
        buckets.setdefault(bucket_start, []).append(candle)

    aggregated: list[Candle] = []
    for bucket_start in sorted(buckets):
        group = buckets[bucket_start]
        aggregated.append(
            Candle(
                time=bucket_start,
                open=group[0].open,
                high=max(item.high for item in group),
                low=min(item.low for item in group),
                close=group[-1].close,
                volume=sum(item.volume for item in group),
            )
        )
    return aggregated
