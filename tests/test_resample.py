from __future__ import annotations

from datetime import date

from app.models import Candle
from app.providers.resample import (
    epoch_to_utc_date,
    floor_utc_day,
    merge_daily_candles,
    normalize_daily_candles,
    resample_daily_candles,
    utc_date_to_epoch,
)


def _ts(year: int, month: int, day: int, extra_seconds: int = 0) -> int:
    return utc_date_to_epoch(date(year, month, day)) + extra_seconds


def test_pre_1970_date_math_and_floor_utc_day() -> None:
    # 1927-12-30T14:30:00Z = -1325583000 -> UTC midnight = -1325635200
    assert _ts(1927, 12, 30) == -1325635200
    assert floor_utc_day(_ts(1927, 12, 30, 14 * 3600 + 30 * 60)) == -1325635200
    assert epoch_to_utc_date(-1325635200) == date(1927, 12, 30)


def test_normalize_and_merge_daily_candles() -> None:
    d1 = _ts(2026, 12, 8)
    d2 = _ts(2026, 12, 9)
    existing = [
        Candle(time=d2 + 52200, open=101.0, high=105.0, low=99.0, close=103.0, volume=500.0),
        Candle(time=d1 + 52200, open=98.0, high=102.0, low=97.0, close=101.0, volume=400.0),
    ]
    incoming = [
        Candle(time=d2, open=101.5, high=106.0, low=100.0, close=105.5, volume=750.0),
        Candle(
            time=_ts(2026, 12, 10, 3600),
            open=105.5,
            high=109.0,
            low=104.0,
            close=108.0,
            volume=900.0,
        ),
    ]

    normalized = normalize_daily_candles(existing)
    assert [c.time for c in normalized] == [d1, d2]

    merged = merge_daily_candles(existing, incoming)
    assert [c.time for c in merged] == [d1, d2, _ts(2026, 12, 10)]
    assert merged[1].close == 105.5
    assert merged[1].volume == 750.0


def test_resample_empty_returns_empty() -> None:
    assert resample_daily_candles([], "1M") == []


def test_resample_pre_1970_and_epoch_straddling_weeks() -> None:
    candles = [
        # 1927-12-30 (Fri): 1W Mon 1927-12-26, 2W Mon 1927-12-19, 1M Dec 1927, 2M Nov-Dec,
        # 3M Q4, 2Y/3Y 1926
        Candle(
            time=_ts(1927, 12, 30, 52200), open=17.5, high=17.8, low=17.4, close=17.66, volume=10.0
        ),
        # Epoch-straddling ISO week: Mon 1969-12-29 & Fri 1970-01-02 share week 1969-12-29
        Candle(
            time=_ts(1969, 12, 29, 52200), open=91.0, high=92.5, low=90.5, close=92.0, volume=20.0
        ),
        Candle(
            time=_ts(1970, 1, 2, 52200), open=92.0, high=93.5, low=91.8, close=93.0, volume=30.0
        ),
    ]

    w1 = resample_daily_candles(candles, "1W")
    assert [epoch_to_utc_date(c.time) for c in w1] == [date(1927, 12, 26), date(1969, 12, 29)]
    assert w1[1].open == 91.0
    assert w1[1].high == 93.5
    assert w1[1].low == 90.5
    assert w1[1].close == 93.0
    assert w1[1].volume == 50.0

    w2 = resample_daily_candles(candles, "2W")
    assert epoch_to_utc_date(w2[0].time) == date(1927, 12, 19)
    assert epoch_to_utc_date(w2[1].time) == date(1969, 12, 22)

    m1 = resample_daily_candles(candles, "1M")
    assert [epoch_to_utc_date(c.time) for c in m1] == [
        date(1927, 12, 1),
        date(1969, 12, 1),
        date(1970, 1, 1),
    ]

    m2 = resample_daily_candles(candles, "2M")
    assert [epoch_to_utc_date(c.time) for c in m2] == [
        date(1927, 11, 1),
        date(1969, 11, 1),
        date(1970, 1, 1),
    ]

    q1 = resample_daily_candles(candles, "3M")
    assert [epoch_to_utc_date(c.time) for c in q1] == [
        date(1927, 10, 1),
        date(1969, 10, 1),
        date(1970, 1, 1),
    ]

    y2 = resample_daily_candles(candles, "2Y")
    assert [epoch_to_utc_date(c.time) for c in y2] == [
        date(1926, 1, 1),
        date(1968, 1, 1),
        date(1970, 1, 1),
    ]

    y3 = resample_daily_candles(candles, "3Y")
    assert [epoch_to_utc_date(c.time) for c in y3] == [
        date(1926, 1, 1),
        date(1968, 1, 1),
    ]


def test_resample_all_higher_timeframes_and_in_progress_bar() -> None:
    candles = [
        # 2024 leap year Feb + May + Q4
        Candle(time=_ts(2024, 2, 28), open=100.0, high=104.0, low=99.0, close=102.0, volume=100.0),
        Candle(time=_ts(2024, 2, 29), open=102.0, high=108.0, low=101.0, close=107.0, volume=150.0),
        Candle(time=_ts(2024, 5, 10), open=110.0, high=115.0, low=109.0, close=114.0, volume=200.0),
        # 2025 + 2026 in-progress bar
        Candle(time=_ts(2025, 1, 2), open=114.0, high=120.0, low=112.0, close=118.0, volume=250.0),
        Candle(time=_ts(2026, 12, 7), open=120.0, high=125.0, low=119.0, close=124.0, volume=300.0),
        Candle(
            time=_ts(2026, 12, 10), open=124.0, high=128.0, low=123.0, close=127.0, volume=350.0
        ),
    ]

    d1 = resample_daily_candles(candles, "1D")
    assert len(d1) == 6

    w2 = resample_daily_candles(candles, "2W")
    assert epoch_to_utc_date(w2[-1].time) == date(2026, 12, 7)
    assert w2[-1].open == 120.0
    assert w2[-1].high == 128.0
    assert w2[-1].close == 127.0
    assert w2[-1].volume == 650.0

    m1 = resample_daily_candles(candles, "1M")
    assert [epoch_to_utc_date(c.time) for c in m1] == [
        date(2024, 2, 1),
        date(2024, 5, 1),
        date(2025, 1, 1),
        date(2026, 12, 1),
    ]
    assert m1[0].high == 108.0
    assert m1[0].volume == 250.0

    m2 = resample_daily_candles(candles, "2M")
    assert [epoch_to_utc_date(c.time) for c in m2] == [
        date(2024, 1, 1),
        date(2024, 5, 1),
        date(2025, 1, 1),
        date(2026, 11, 1),
    ]

    q3 = resample_daily_candles(candles, "3M")
    assert [epoch_to_utc_date(c.time) for c in q3] == [
        date(2024, 1, 1),
        date(2024, 4, 1),
        date(2025, 1, 1),
        date(2026, 10, 1),
    ]

    y1 = resample_daily_candles(candles, "1Y")
    assert [epoch_to_utc_date(c.time) for c in y1] == [
        date(2024, 1, 1),
        date(2025, 1, 1),
        date(2026, 1, 1),
    ]

    y2 = resample_daily_candles(candles, "2Y")
    assert [epoch_to_utc_date(c.time) for c in y2] == [
        date(2024, 1, 1),
        date(2026, 1, 1),
    ]
    assert y2[0].open == 100.0
    assert y2[0].close == 118.0
    assert y2[0].volume == 700.0

    y3 = resample_daily_candles(candles, "3Y")
    assert [epoch_to_utc_date(c.time) for c in y3] == [
        date(2022, 1, 1),
        date(2025, 1, 1),
    ]
    assert y3[1].open == 114.0
    assert y3[1].close == 127.0


def test_resample_preserves_and_unions_candle_flags() -> None:
    candles = [
        Candle(
            time=_ts(1960, 1, 4),
            open=59.9,
            high=59.9,
            low=59.9,
            close=59.9,
            volume=100.0,
            flags=["synthetic_ohlc"],
        ),
        Candle(
            time=_ts(1960, 1, 5),
            open=60.0,
            high=60.8,
            low=59.7,
            close=60.4,
            volume=200.0,
            flags=["roll_suspect"],
        ),
    ]
    d1 = resample_daily_candles(candles, "1D")
    assert d1[0].flags == ["synthetic_ohlc"]
    assert d1[1].flags == ["roll_suspect"]

    w1 = resample_daily_candles(candles, "1W")
    assert len(w1) == 1
    assert w1[0].flags == ["synthetic_ohlc", "roll_suspect"]
