from __future__ import annotations

import pytest

from app.models import Candle
from app.providers.resample import resample_candles


def test_resample_empty_returns_empty() -> None:
    assert resample_candles([]) == []


def test_resample_invalid_bucket_raises() -> None:
    with pytest.raises(ValueError, match="positive"):
        resample_candles([], bucket_seconds=0)


def test_resample_4h_utc_buckets_and_deduplicates() -> None:
    # 2026-12-10T00:00:00Z = 1796860800 (divisible by 14400)
    t0 = 1796860800
    candles = [
        # Out-of-order + duplicate timestamp for bucket 0
        Candle(time=t0 + 7200, open=105.0, high=112.0, low=103.0, close=110.0, volume=200.0),
        Candle(time=t0, open=99.0, high=101.0, low=98.0, close=100.0, volume=50.0),
        Candle(time=t0, open=100.0, high=106.0, low=99.5, close=105.0, volume=100.0),
        Candle(time=t0 + 10800, open=110.0, high=111.0, low=102.0, close=104.0, volume=150.0),
        # Bucket 1 (t0 + 14400)
        Candle(time=t0 + 14400, open=104.0, high=109.0, low=101.0, close=108.0, volume=300.0),
        Candle(time=t0 + 18000, open=108.0, high=115.0, low=107.0, close=114.0, volume=250.0),
    ]

    result = resample_candles(candles, bucket_seconds=14400)
    assert len(result) == 2

    b0, b1 = result
    assert b0.time == t0
    assert b0.open == 100.0
    assert b0.high == 112.0
    assert b0.low == 99.5
    assert b0.close == 104.0
    assert b0.volume == 450.0

    assert b1.time == t0 + 14400
    assert b1.open == 104.0
    assert b1.high == 115.0
    assert b1.low == 101.0
    assert b1.close == 114.0
    assert b1.volume == 550.0
