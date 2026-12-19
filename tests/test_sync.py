from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from app.config import Settings
from app.models import Candle, DailyHistorySnapshot
from app.providers.resample import utc_date_to_epoch
from app.storage import LocalFileCandleStore
from app.sync import main, sync_all_instruments


def _ts(year: int, month: int, day: int, extra_seconds: int = 0) -> int:
    return utc_date_to_epoch(date(year, month, day)) + extra_seconds


def _yahoo_daily_payload(
    timestamps: list[int],
    opens: list[float | None],
    highs: list[float | None],
    lows: list[float | None],
    closes: list[float | None],
    volumes: list[float | None],
) -> dict[str, object]:
    return {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketPrice": closes[-1] if closes else 100.0},
                    "timestamp": timestamps,
                    "indicators": {
                        "quote": [
                            {
                                "open": opens,
                                "high": highs,
                                "low": lows,
                                "close": closes,
                                "volume": volumes,
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }


async def test_sync_full_backfill_sanitizes_pre1962_and_merges_btc_tail(tmp_path: Path) -> None:
    seen_yahoo_periods: dict[str, tuple[str, str]] = {}
    seen_binance_limits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "finance.yahoo.com" in request.url.host:
            sym = request.url.path.rsplit("/", 1)[-1].replace("%5E", "^").replace("%3D", "=")
            assert "range" not in request.url.params
            seen_yahoo_periods[sym] = (
                request.url.params["period1"],
                request.url.params["period2"],
            )
            if sym == "^GSPC":
                return httpx.Response(
                    200,
                    json=_yahoo_daily_payload(
                        # Include pre-1962 bar with 0.0 OHL alongside valid close + modern bar
                        [_ts(1927, 12, 30, 52200), _ts(2026, 12, 10, 52200)],
                        [0.0, 6060.0],
                        [0.0, 6095.0],
                        [0.0, 6045.0],
                        [17.66, 6084.5],
                        [None, 3_500_000_000.0],
                    ),
                )
            if sym == "BTC-USD":
                return httpx.Response(
                    200,
                    json=_yahoo_daily_payload(
                        [_ts(2014, 9, 17), _ts(2026, 12, 9)],
                        [465.0, 95000.0],
                        [468.0, 96200.0],
                        [452.0, 94500.0],
                        [457.0, 96000.0],
                        [21_000_000.0, 42_000.0],
                    ),
                )
            return httpx.Response(
                200,
                json=_yahoo_daily_payload(
                    [_ts(2000, 8, 30, 14400), _ts(2026, 12, 10, 14400)],
                    [100.0, 200.0],
                    [105.0, 210.0],
                    [98.0, 195.0],
                    [102.0, 205.0],
                    [5000.0, 8000.0],
                ),
            )

        if request.url.host == "api.binance.com" and request.url.path == "/api/v3/klines":
            seen_binance_limits.append(request.url.params["limit"])
            t_dec9 = _ts(2026, 12, 9) * 1000
            t_dec10 = _ts(2026, 12, 10) * 1000
            return httpx.Response(
                200,
                json=[
                    [
                        t_dec9,
                        "95100",
                        "96500",
                        "94800",
                        "96123",
                        "31000",
                        t_dec9 + 86_399_999,
                        "2979813000.0",
                        1000,
                        "15000",
                        "1440000000.0",
                        "0",
                    ],
                    [
                        t_dec10,
                        "96123",
                        "97800",
                        "95900",
                        "97420.5",
                        "28500",
                        t_dec10 + 86_399_999,
                        "2776484250.0",
                        1200,
                        "14000",
                        "1360000000.0",
                        "0",
                    ],
                ],
            )
        return httpx.Response(404)

    store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, errors = await sync_all_instruments(
            settings=Settings(app_env="test"),
            http_client=client,
            candle_store=store,
        )

    from app.instruments import CORE_INSTRUMENTS

    expected_yahoo = {
        spec.history_symbol for spec in CORE_INSTRUMENTS if spec.history_provider == "yahoo"
    }
    expected_binance_tails = sum(
        1 for spec in CORE_INSTRUMENTS if spec.history_tail_provider == "binance"
    )
    assert errors == []
    assert len(results) == len(CORE_INSTRUMENTS)
    assert all(r.mode == "full" for r in results)
    assert set(seen_yahoo_periods) == expected_yahoo
    for p1, p2 in seen_yahoo_periods.values():
        assert p1 == "-2208988800"
        assert int(p2) > 1_700_000_000
    assert len(seen_binance_limits) == expected_binance_tails
    assert all(limit == "35" for limit in seen_binance_limits)

    us500 = await store.load_daily("US500")
    assert us500 is not None
    assert us500.schema_version == 2
    assert us500.upstream_symbol == "^GSPC"
    assert us500.candles[0].time == _ts(1927, 12, 30)
    assert us500.candles[0].open == 17.66
    assert us500.candles[0].high == 17.66
    assert us500.candles[0].low == 17.66
    assert us500.candles[0].flags == ["synthetic_ohlc"]
    assert us500.candles[1].flags == []

    btc = await store.load_daily("BTCUSD")
    assert btc is not None
    assert btc.provider == "yahoo+binance"
    assert [c.time for c in btc.candles] == [_ts(2014, 9, 17), _ts(2026, 12, 9), _ts(2026, 12, 10)]
    # Binance tail overwrote Dec 9 and added Dec 10 (USDT quote volume) keeping 2014 history
    assert btc.candles[0].close == 457.0
    assert btc.candles[1].close == 96123.0
    assert btc.candles[1].volume == 2_979_813_000.0
    assert btc.candles[2].close == 97420.5
    assert btc.candles[2].volume == 2_776_484_250.0


async def test_sync_incremental_merge_and_binance_451_resilience(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert")
    await store.save_daily(
        DailyHistorySnapshot(
            symbol="BTCUSD",
            provider="yahoo",
            upstream_symbol="BTC-USD",
            synced_at=datetime(2026, 12, 9, 0, 15, 0, tzinfo=UTC),
            candles=[
                Candle(
                    time=_ts(2014, 9, 17),
                    open=465.0,
                    high=468.0,
                    low=452.0,
                    close=457.0,
                    volume=10.0,
                ),
                Candle(
                    time=_ts(2026, 12, 8),
                    open=93000.0,
                    high=94000.0,
                    low=92500.0,
                    close=93500.0,
                    volume=100.0,
                ),
            ],
        )
    )

    seen_ranges: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "finance.yahoo.com" in request.url.host:
            seen_ranges.append(request.url.params["range"])
            return httpx.Response(
                200,
                json=_yahoo_daily_payload(
                    [_ts(2026, 12, 8), _ts(2026, 12, 10)],
                    [93100.0, 96000.0],
                    [94200.0, 97600.0],
                    [92600.0, 95500.0],
                    [93600.0, 97400.0],
                    [110.0, 150.0],
                ),
            )
        if request.url.host == "api.binance.com":
            return httpx.Response(451, json={"msg": "Geo blocked"})
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, errors = await sync_all_instruments(
            settings=Settings(app_env="test"),
            http_client=client,
            candle_store=store,
            symbols=["BTCUSD"],
        )

    assert errors == []
    assert len(results) == 1
    assert results[0].mode == "incremental"
    assert results[0].provider == "yahoo"
    assert seen_ranges == ["1mo"]

    btc = await store.load_daily("BTCUSD")
    assert btc is not None
    assert [c.time for c in btc.candles] == [_ts(2014, 9, 17), _ts(2026, 12, 8), _ts(2026, 12, 10)]
    assert btc.candles[1].close == 93600.0


async def test_sync_consecutive_yahoo_outage_preserves_2014_btc_history(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert")
    await store.save_daily(
        DailyHistorySnapshot(
            symbol="BTCUSD",
            provider="binance",
            upstream_symbol="BTCUSDT",
            synced_at=datetime(2026, 12, 9, 0, 15, 0, tzinfo=UTC),
            candles=[
                Candle(
                    time=_ts(2014, 9, 17),
                    open=465.0,
                    high=468.0,
                    low=452.0,
                    close=457.0,
                    volume=10.0,
                ),
            ],
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "finance.yahoo.com" in request.url.host:
            return httpx.Response(503)
        if request.url.host == "api.binance.com":
            t_dec10 = _ts(2026, 12, 10) * 1000
            return httpx.Response(
                200,
                json=[
                    [
                        t_dec10,
                        "96000",
                        "97600",
                        "95500",
                        "97400",
                        "150",
                        t_dec10 + 86_399_999,
                        "14550000.0",
                        100,
                        "75",
                        "7275000.0",
                        "0",
                    ]
                ],
            )
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, errors = await sync_all_instruments(
            settings=Settings(app_env="test"),
            http_client=client,
            candle_store=store,
            symbols=["BTCUSD"],
        )

    assert errors == []
    assert len(results) == 1
    btc = await store.load_daily("BTCUSD")
    assert btc is not None
    assert [c.time for c in btc.candles] == [_ts(2014, 9, 17), _ts(2026, 12, 10)]


def test_sync_cli_fails_when_no_store_configured(monkeypatch: object) -> None:
    # Ensure main() exits non-zero when neither HISTORY_GCS_BUCKET nor HISTORY_LOCAL_DIR is set
    import pytest

    mp = pytest.MonkeyPatch()
    mp.setenv("HISTORY_GCS_BUCKET", "")
    mp.setenv("HISTORY_LOCAL_DIR", "")
    try:
        exit_code = main(["--symbol", "US500"])
        assert exit_code == 1
    finally:
        mp.undo()


async def test_sync_coarse_snapshot_self_heals_to_full_daily_history(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert")
    # Seed 60 quarterly-spaced candles (simulating Yahoo range=max downgrade)
    start = _ts(2000, 1, 1)
    coarse_candles = [
        Candle(
            time=start + idx * 90 * 86_400,
            open=1000.0 + idx,
            high=1010.0 + idx,
            low=990.0 + idx,
            close=1005.0 + idx,
            volume=100.0,
        )
        for idx in range(60)
    ]
    await store.save_daily(
        DailyHistorySnapshot(
            symbol="US500",
            provider="yahoo",
            upstream_symbol="^GSPC",
            synced_at=datetime(2026, 12, 10, 0, 15, 0, tzinfo=UTC),
            candles=coarse_candles,
        )
    )

    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "finance.yahoo.com" in request.url.host:
            seen_params.append(dict(request.url.params))
            return httpx.Response(
                200,
                json=_yahoo_daily_payload(
                    [_ts(1927, 12, 30), _ts(1928, 1, 3), _ts(2026, 12, 11)],
                    [17.66, 17.76, 6080.0],
                    [17.66, 17.76, 6100.0],
                    [17.66, 17.76, 6050.0],
                    [17.66, 17.76, 6090.0],
                    [0.0, 0.0, 1_000_000.0],
                ),
            )
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, errors = await sync_all_instruments(
            settings=Settings(app_env="test"),
            http_client=client,
            candle_store=store,
            symbols=["US500"],
        )

    assert errors == []
    assert len(results) == 1
    assert results[0].mode == "full"
    assert results[0].candle_count == 3
    assert results[0].first_date == "1927-12-30"
    assert seen_params and "period1" in seen_params[0] and "range" not in seen_params[0]


async def test_sync_v1_schema_and_tail_gap_escalate_to_full_backfill(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert")
    # 1. Legacy schema_version=1 snapshot triggers automatic full self-heal
    await store.save_daily(
        DailyHistorySnapshot(
            schema_version=1,
            symbol="US100",
            provider="yahoo",
            upstream_symbol="^NDX",
            synced_at=datetime(2026, 12, 10, 0, 15, 0, tzinfo=UTC),
            candles=[
                Candle(
                    time=_ts(2026, 12, 9),
                    open=21000.0,
                    high=21100.0,
                    low=20900.0,
                    close=21050.0,
                    volume=1_000_000.0,
                )
            ],
        )
    )
    # 2. v2 snapshot with missing 15-day gap before 1mo incremental tail triggers gap escalation
    await store.save_daily(
        DailyHistorySnapshot(
            schema_version=2,
            symbol="XAUUSD",
            provider="yahoo",
            upstream_symbol="GC=F",
            synced_at=datetime(2026, 11, 20, 0, 15, 0, tzinfo=UTC),
            candles=[
                Candle(
                    time=_ts(2026, 11, 19),
                    open=2600.0,
                    high=2620.0,
                    low=2590.0,
                    close=2610.0,
                    volume=1000.0,
                )
            ],
        )
    )

    seen_calls: dict[str, list[dict[str, str]]] = {"^NDX": [], "GC=F": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if "finance.yahoo.com" in request.url.host:
            sym = request.url.path.rsplit("/", 1)[-1].replace("%3D", "=").replace("%5E", "^")
            seen_calls[sym].append(dict(request.url.params))
            if sym == "^NDX":
                return httpx.Response(
                    200,
                    json=_yahoo_daily_payload(
                        [_ts(1985, 10, 1), _ts(2026, 12, 11)],
                        [110.0, 21400.0],
                        [112.0, 21580.0],
                        [109.0, 21350.0],
                        [111.0, 21540.0],
                        [1000.0, 5000.0],
                    ),
                )
            if "range" in request.url.params:
                return httpx.Response(
                    200,
                    json=_yahoo_daily_payload(
                        [_ts(2026, 12, 10), _ts(2026, 12, 11)],
                        [2700.0, 2710.0],
                        [2720.0, 2730.0],
                        [2690.0, 2700.0],
                        [2710.0, 2720.0],
                        [1000.0, 1200.0],
                    ),
                )
            return httpx.Response(
                200,
                json=_yahoo_daily_payload(
                    [_ts(2000, 8, 30), _ts(2026, 12, 10), _ts(2026, 12, 11)],
                    [275.0, 2700.0, 2795.0],
                    [277.0, 2720.0, 2810.0],
                    [274.0, 2690.0, 2785.0],
                    [276.0, 2710.0, 2805.0],
                    [100.0, 1000.0, 1200.0],
                ),
            )
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, errors = await sync_all_instruments(
            settings=Settings(app_env="test"),
            http_client=client,
            candle_store=store,
            symbols=["US100", "XAUUSD"],
        )

    assert errors == []
    assert [r.mode for r in results] == ["full", "full"]
    assert len(seen_calls["^NDX"]) == 1 and "period1" in seen_calls["^NDX"][0]
    # GC=F tried incremental 1mo first, noticed 21-day stitch gap, then ran full period1/period2
    assert len(seen_calls["GC=F"]) == 2
    assert "range" in seen_calls["GC=F"][0]
    assert "period1" in seen_calls["GC=F"][1]
    xau = await store.load_daily("XAUUSD")
    assert xau is not None
    assert xau.candles[-1].flags == ["roll_suspect"]


async def test_sync_etf_split_mismatch_escalates_to_full_backfill(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert")
    await store.save_daily(
        DailyHistorySnapshot(
            schema_version=2,
            symbol="UNG",
            provider="yahoo",
            upstream_symbol="UNG",
            synced_at=datetime(2026, 12, 9, 0, 15, 0, tzinfo=UTC),
            candles=[
                Candle(time=_ts(2024, 1, 2), open=5.0, high=5.1, low=4.9, close=5.0, volume=100.0),
                Candle(
                    time=_ts(2026, 12, 8), open=10.0, high=10.2, low=9.8, close=10.0, volume=100.0
                ),
                Candle(
                    time=_ts(2026, 12, 9), open=10.1, high=10.3, low=9.9, close=10.1, volume=100.0
                ),
            ],
        )
    )

    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "finance.yahoo.com" in request.url.host:
            seen_params.append(dict(request.url.params))
            if "range" in request.url.params:
                # 1:4 reverse split adjusted Dec 8 close from 10.0 -> 40.0
                return httpx.Response(
                    200,
                    json=_yahoo_daily_payload(
                        [_ts(2026, 12, 8), _ts(2026, 12, 10)],
                        [39.5, 40.4],
                        [40.5, 41.0],
                        [39.0, 40.0],
                        [40.0, 40.8],
                        [1000.0, 1200.0],
                    ),
                )
            return httpx.Response(
                200,
                json=_yahoo_daily_payload(
                    [_ts(2024, 1, 2), _ts(2026, 12, 8), _ts(2026, 12, 10)],
                    [20.0, 39.5, 40.4],
                    [20.4, 40.5, 41.0],
                    [19.6, 39.0, 40.0],
                    [20.0, 40.0, 40.8],
                    [100.0, 1000.0, 1200.0],
                ),
            )
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, errors = await sync_all_instruments(
            settings=Settings(app_env="test"),
            http_client=client,
            candle_store=store,
            symbols=["UNG"],
        )

    assert errors == []
    assert results[0].mode == "full"
    assert len(seen_params) == 2
    assert "range" in seen_params[0]
    assert "period1" in seen_params[1]
    ung = await store.load_daily("UNG")
    assert ung is not None
    assert ung.candles[0].close == 20.0


async def test_sync_index_scope_and_modulo_sharding(tmp_path: Path) -> None:
    from app.instruments import get_index_constituents

    store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert")
    ibex = get_index_constituents("IBEX35")
    assert len(ibex) >= 33

    def handler(request: httpx.Request) -> httpx.Response:
        if "finance.yahoo.com" in request.url.host:
            return httpx.Response(
                200,
                json=_yahoo_daily_payload(
                    [_ts(2026, 12, 9), _ts(2026, 12, 10)],
                    [10.0, 10.5],
                    [10.8, 11.0],
                    [9.8, 10.2],
                    [10.5, 10.8],
                    [1000.0, 1200.0],
                ),
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        r0, e0 = await sync_all_instruments(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=client,
            candle_store=store,
            indices=["IBEX35"],
            shard_index=0,
            shard_count=2,
            retry_delay_seconds=0.0,
        )
        r1, e1 = await sync_all_instruments(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=client,
            candle_store=store,
            indices=["IBEX35"],
            shard_index=1,
            shard_count=2,
            retry_delay_seconds=0.0,
        )

    assert e0 == [] and e1 == []
    seen = {r.symbol for r in r0} | {r.symbol for r in r1}
    assert seen == {spec.symbol for spec in ibex}
    assert not ({r.symbol for r in r0} & {r.symbol for r in r1})


def test_sync_cli_empty_shard_exits_zero(tmp_path: Path) -> None:
    import pytest

    mp = pytest.MonkeyPatch()
    mp.setenv("HISTORY_GCS_BUCKET", "")
    mp.setenv("HISTORY_LOCAL_DIR", str(tmp_path))
    mp.setenv("CLOUD_RUN_TASK_INDEX", "5")
    mp.setenv("CLOUD_RUN_TASK_COUNT", "10")
    try:
        # Single symbol with shard_index=5 of 10 yields an empty shard slice -> exit 0.
        assert main(["--symbol", "US500"]) == 0
    finally:
        mp.undo()


async def test_sync_retries_multiple_times_before_succeeding(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(429, json={"error": "rate limit"})
        return httpx.Response(
            200,
            json=_yahoo_daily_payload(
                [_ts(2026, 12, 9), _ts(2026, 12, 10)],
                [100.0, 101.0],
                [102.0, 103.0],
                [99.0, 100.0],
                [101.0, 102.5],
                [5000.0, 6000.0],
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, errors = await sync_all_instruments(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=client,
            candle_store=store,
            symbols=["AAPL"],
            retry_delay_seconds=0.0,
            max_retries=2,
        )

    assert errors == []
    assert len(results) == 1
    assert attempts >= 3
