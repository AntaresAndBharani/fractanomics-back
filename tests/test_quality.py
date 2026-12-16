from __future__ import annotations

from datetime import UTC, date, datetime

import httpx

from app.models import Candle
from app.providers.binance import BinanceProvider
from app.providers.quality import (
    annotate_daily_candles,
    detect_tail_continuity_gap,
    prune_unclosed_existing_candles,
)
from app.providers.resample import utc_date_to_epoch
from app.providers.yahoo import YahooFinanceProvider


def _ts(year: int, month: int, day: int, extra_seconds: int = 0) -> int:
    return utc_date_to_epoch(date(year, month, day)) + extra_seconds


def test_annotate_synthetic_ohlc_with_nonzero_volume_and_preserve_flag() -> None:
    candles = [
        # Pre-1962 ^GSPC bars frequently have volume > 0 with flat O=H=L=C
        Candle(
            time=_ts(1955, 1, 3),
            open=35.5,
            high=35.5,
            low=35.5,
            close=35.5,
            volume=2_150_000.0,
        ),
        Candle(
            time=_ts(1962, 1, 3),
            open=70.9,
            high=71.3,
            low=70.4,
            close=71.1,
            volume=3_100_000.0,
        ),
        # Explicitly tagged by upstream clamp even if high/low differed slightly
        Candle(
            time=_ts(1928, 1, 3),
            open=17.7,
            high=17.9,
            low=17.7,
            close=17.7,
            volume=0.0,
            flags=["synthetic_ohlc"],
        ),
    ]
    annotated = annotate_daily_candles(candles, asset_class="equity_index")
    assert annotated[0].flags == ["synthetic_ohlc"]
    assert annotated[1].flags == []
    assert annotated[2].flags == ["synthetic_ohlc"]


def test_annotate_roll_suspect_only_on_continuous_futures() -> None:
    base_candles: list[Candle] = []
    price = 2500.0
    for idx in range(25):
        day_ts = _ts(2026, 1, 1) + idx * 86_400
        open_p = price * 1.001
        close_p = price * 1.002
        if idx == 22:
            # Simulate a 2.8% overnight front-month contract roll gap (> 3x 0.4% baseline & >= 1.5%)
            open_p = price * 1.028
            close_p = price * 1.029
        base_candles.append(
            Candle(
                time=day_ts,
                open=open_p,
                high=max(open_p, close_p) * 1.002,
                low=min(open_p, close_p) * 0.998,
                close=close_p,
                volume=10_000.0,
            )
        )
        price = close_p

    fut = annotate_daily_candles(base_candles, asset_class="continuous_futures")
    assert fut[22].flags == ["roll_suspect"]
    assert all(c.flags == [] for idx, c in enumerate(fut) if idx != 22)

    eq = annotate_daily_candles(base_candles, asset_class="equity_index")
    assert all(c.flags == [] for c in eq)

    crypto = annotate_daily_candles(base_candles, asset_class="crypto_spot")
    assert all(c.flags == [] for c in crypto)


async def test_binance_uses_quote_volume_and_skips_unclosed_daily_bar() -> None:
    dec10_open_ms = _ts(2026, 12, 10) * 1000
    dec10_close_ms = dec10_open_ms + 86_400_000 - 1
    dec11_open_ms = _ts(2026, 12, 11) * 1000
    dec11_close_ms = dec11_open_ms + 86_400_000 - 1
    now_ms = dec11_open_ms + 15 * 60 * 1000  # 2026-12-11T00:15:00Z (sync time)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[
                [
                    dec10_open_ms,
                    "96000.0",
                    "97500.0",
                    "95500.0",
                    "97000.0",
                    "25000.0",  # base BTC volume (ignored)
                    dec10_close_ms,
                    "2415000000.0",  # quote USDT volume (used)
                    1000,
                    "12000.0",
                    "1150000000.0",
                    "0",
                ],
                [
                    dec11_open_ms,
                    "97000.0",
                    "97200.0",
                    "96900.0",
                    "97100.0",
                    "300.0",
                    dec11_close_ms,  # unclosed (>= now_ms)
                    "29100000.0",
                    50,
                    "150.0",
                    "14550000.0",
                    "0",
                ],
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = BinanceProvider(client=client, now_ms=lambda: now_ms)
        candles = await provider.fetch_daily_candles("BTCUSDT", full_history=False)

    assert len(candles) == 1
    assert candles[0].time == _ts(2026, 12, 10)
    assert candles[0].volume == 2_415_000_000.0


async def test_yahoo_excludes_unclosed_active_session_and_keeps_closed_session() -> None:
    dec10_session = _ts(2026, 12, 10, 14 * 3600 + 30 * 60)
    dec11_session = _ts(2026, 12, 11, 14 * 3600 + 30 * 60)
    dec11_end = _ts(2026, 12, 11, 21 * 3600)

    def make_payload() -> dict[str, object]:
        return {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 6090.0,
                            "currentTradingPeriod": {
                                "regular": {"start": dec11_session, "end": dec11_end}
                            },
                        },
                        "timestamp": [dec10_session, dec11_session],
                        "indicators": {
                            "quote": [
                                {
                                    "open": [6050.0, 6080.0],
                                    "high": [6075.0, 6100.0],
                                    "low": [6040.0, 6070.0],
                                    "close": [6065.0, 6090.0],
                                    "volume": [1_000_000.0, 500_000.0],
                                }
                            ]
                        },
                    }
                ],
                "error": None,
            }
        }

    # Mid-session (16:00 UTC < 21:00 UTC close): Dec 11 bar is dropped
    mid_session_ts = float(_ts(2026, 12, 11, 16 * 3600))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=make_payload()))
    ) as client:
        provider_open = YahooFinanceProvider(client=client, clock=lambda: mid_session_ts)
        open_bars = await provider_open.fetch_daily_candles("^GSPC", full_history=False)
        assert [c.time for c in open_bars] == [_ts(2026, 12, 10)]

        # Post-close (22:00 UTC >= 21:00 UTC close): Dec 11 bar is closed and kept
        post_close_ts = float(_ts(2026, 12, 11, 22 * 3600))
        provider_closed = YahooFinanceProvider(client=client, clock=lambda: post_close_ts)
        closed_bars = await provider_closed.fetch_daily_candles("^GSPC", full_history=False)
        assert [c.time for c in closed_bars] == [_ts(2026, 12, 10), _ts(2026, 12, 11)]


def test_detect_tail_continuity_gap_and_prune_unclosed_existing() -> None:
    existing_5d = [
        Candle(time=_ts(1933, 3, 3), open=5.0, high=5.0, low=5.0, close=5.0),
        # Historical 1933 Bank Holiday gap (12 days) inside existing is NOT flagged
        Candle(time=_ts(1933, 3, 15), open=6.0, high=6.0, low=6.0, close=6.0),
        Candle(time=_ts(2026, 11, 20), open=100.0, high=101.0, low=99.0, close=100.5),
    ]
    # Normal weekend / holiday stitch (5 days <= 12): ok
    ok_tail = [Candle(time=_ts(2026, 11, 25), open=101.0, high=102.0, low=100.0, close=101.5)]
    has_gap, gap_days = detect_tail_continuity_gap(existing_5d, ok_tail, trading_days_per_week=5)
    assert has_gap is False
    assert gap_days == 5

    # 10-day China Golden Week / Lunar New Year holiday gap (10 <= 12): ok
    holiday_tail = [Candle(time=_ts(2026, 11, 30), open=101.0, high=102.0, low=100.0, close=101.5)]
    has_holiday_gap, holiday_days = detect_tail_continuity_gap(
        existing_5d, holiday_tail, trading_days_per_week=5
    )
    assert has_holiday_gap is False
    assert holiday_days == 10

    # Missed 14-day gap at stitch boundary (> 12): triggers escalation
    gappy_tail = [Candle(time=_ts(2026, 12, 4), open=101.0, high=102.0, low=100.0, close=101.5)]
    has_gap2, gap_days2 = detect_tail_continuity_gap(
        existing_5d, gappy_tail, trading_days_per_week=5
    )
    assert has_gap2 is True
    assert gap_days2 == 14

    # 24/7 crypto: 3-day stitch gap > 2 days triggers
    crypto_existing = [
        Candle(time=_ts(2026, 12, 7), open=95000.0, high=96000.0, low=94000.0, close=95500.0)
    ]
    crypto_tail = [
        Candle(time=_ts(2026, 12, 10), open=97000.0, high=98000.0, low=96000.0, close=97500.0)
    ]
    c_gap, c_days = detect_tail_continuity_gap(
        crypto_existing, crypto_tail, trading_days_per_week=7
    )
    assert c_gap is True
    assert c_days == 3

    # Ghost unclosed bar pruning removes today's bar leaked in earlier snapshot
    today = datetime(2026, 12, 13, 0, 15, tzinfo=UTC)
    today_epoch = _ts(2026, 12, 13)
    ghost_existing = [
        Candle(time=_ts(2026, 12, 12), open=95000.0, high=96000.0, low=94000.0, close=95500.0),
        Candle(time=_ts(2026, 12, 13), open=95500.0, high=95600.0, low=95400.0, close=95550.0),
    ]
    cleaned = prune_unclosed_existing_candles(
        ghost_existing,
        [Candle(time=_ts(2026, 12, 12), open=95000.0, high=96000.0, low=94000.0, close=95500.0)],
        today_utc_epoch=today_epoch,
        trading_days_per_week=7,
    )
    assert [c.time for c in cleaned] == [_ts(2026, 12, 12)]
    assert int(today.timestamp()) >= today_epoch


def test_etf_exempt_from_roll_suspect_and_split_mismatch_detector() -> None:
    from app.providers.quality import detect_split_adjustment_mismatch

    candles = [
        Candle(time=_ts(2026, 1, 5), open=100.0, high=101.0, low=99.0, close=100.0),
        Candle(time=_ts(2026, 1, 6), open=112.0, high=113.0, low=111.0, close=112.5),
        Candle(time=_ts(2026, 1, 7), open=113.0, high=114.0, low=112.0, close=113.5),
    ]
    etf_annotated = annotate_daily_candles(candles, asset_class="etf")
    assert all(c.flags == [] for c in etf_annotated)

    split_incoming = [
        Candle(time=_ts(2026, 1, 6), open=28.0, high=28.5, low=27.8, close=28.125),
        Candle(time=_ts(2026, 1, 7), open=28.2, high=28.7, low=28.0, close=28.4),
    ]
    assert detect_split_adjustment_mismatch(candles, split_incoming) is True
    assert detect_split_adjustment_mismatch(candles, candles[1:]) is False


async def test_yahoo_maps_east_of_utc_sessions_to_local_exchange_dates() -> None:
    # Sydney Monday 2026-12-14 10:00 AEDT (UTC+11) == 2026-12-13 23:00 UTC!
    sydney_open_utc = _ts(2026, 12, 13, 23 * 3600)
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {
                        "instrumentType": "INDEX",
                        "exchangeTimezoneName": "Australia/Sydney",
                        "gmtoffset": 39600,
                        "regularMarketPrice": 8721.8,
                    },
                    "timestamp": [sydney_open_utc],
                    "indicators": {
                        "quote": [
                            {
                                "open": [8700.0],
                                "high": [8750.0],
                                "low": [8690.0],
                                "close": [8721.8],
                                "volume": [500000.0],
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }
    later_ts = float(_ts(2026, 12, 15, 12 * 3600))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    ) as client:
        provider = YahooFinanceProvider(client=client, clock=lambda: later_ts)
        bars = await provider.fetch_daily_candles("^AXJO", full_history=False)
    assert [c.time for c in bars] == [_ts(2026, 12, 14)]
