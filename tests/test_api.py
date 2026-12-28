from __future__ import annotations

import gzip
import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from app.config import Settings
from app.instruments import ALL_CURATED_INSTRUMENTS, CORE_INSTRUMENTS
from app.main import create_app
from app.models import SUPPORTED_INTERVALS, Candle, DailyHistorySnapshot
from app.providers.resample import utc_date_to_epoch
from app.storage import LocalFileCandleStore
from tests.auth_helpers import authenticate_test_app


def _ts(year: int, month: int, day: int) -> int:
    return utc_date_to_epoch(date(year, month, day))


def _yahoo_chart_payload(
    price: float,
    prev_close: float,
    timestamps: list[int],
    *,
    instrument_type: str = "INDEX",
    currency: str = "USD",
    symbol: str = "^GSPC",
    long_name: str | None = None,
) -> dict[str, object]:
    opens = [price - 5.0 + idx for idx in range(len(timestamps))]
    highs = [price + 4.0 + idx for idx in range(len(timestamps))]
    lows = [price - 8.0 + idx for idx in range(len(timestamps))]
    closes = [price - 1.0 + idx for idx in range(len(timestamps))]
    volumes: list[float] = [1000.0 + idx * 100 for idx in range(len(timestamps))]

    meta: dict[str, object] = {
        "symbol": symbol,
        "instrumentType": instrument_type,
        "currency": currency,
        "regularMarketPrice": price,
        "previousClose": prev_close,
        "chartPreviousClose": prev_close - 10.0,
    }
    if long_name:
        meta["longName"] = long_name

    return {
        "chart": {
            "result": [
                {
                    "meta": meta,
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


def _make_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_health_endpoints() -> None:
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(lambda _: httpx.Response(200, json={})),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for path in ("/health", "/api/v1/health"):
            res = await client.get(path)
            assert res.status_code == 200
            body = res.json()
            assert body["status"] == "ok"
            assert body["service"] == "fractanomics-back"
            assert body["environment"] == "test"


async def test_catalog_108_instruments_and_binance_batch_failover() -> None:
    binance_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/ticker/24hr":
            binance_hosts.append(request.url.host)
            if request.url.host == "api.binance.com":
                return httpx.Response(451, json={"msg": "Geo blocked"})
            symbols_raw = request.url.params.get("symbols")
            assert symbols_raw is not None
            requested_syms = json.loads(symbols_raw)
            return httpx.Response(
                200,
                json=[
                    {
                        "symbol": sym,
                        "lastPrice": "123.45",
                        "priceChange": "3.45",
                        "priceChangePercent": "2.87",
                    }
                    for sym in requested_syms
                ],
            )
        if "finance.yahoo.com" in request.url.host:
            return httpx.Response(
                200,
                json=_yahoo_chart_payload(100.0, 99.0, [1796860800, 1796947200]),
            )
        return httpx.Response(404)

    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(handler),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        cat_res = await client.get("/api/v1/markets/catalog")
        assert cat_res.status_code == 200
        cat_body = cat_res.json()
        assert len(CORE_INSTRUMENTS) == 110
        assert cat_body["count"] == len(ALL_CURATED_INSTRUMENTS)
        ibex = next(i for i in cat_body["instruments"] if i["symbol"] == "IBEX35")
        assert ibex["currency"] == "EUR"
        assert ibex["group"] == "indices"
        assert any(
            i["symbol"] == "CSI300" and i["currency"] == "CNY" for i in cat_body["instruments"]
        )
        assert any(
            i["symbol"] == "HSTECH" and i["currency"] == "HKD" for i in cat_body["instruments"]
        )
        aapl = next(i for i in cat_body["instruments"] if i["symbol"] == "AAPL")
        assert aapl["group"] == "stocks"
        assert aapl["asset_class"] == "equity"
        assert "US500" in aapl["indices"]
        natgas = next(i for i in cat_body["instruments"] if i["symbol"] == "NATGAS")
        assert natgas["asset_class"] == "continuous_futures"
        assert natgas["group"] == "commodities"
        ibit = next(i for i in cat_body["instruments"] if i["symbol"] == "IBIT")
        assert ibit["group"] == "crypto_etfs"
        assert ibit["asset_class"] == "etf"

        ibex_stocks_res = await client.get("/api/v1/markets/catalog?group=stocks&index=IBEX35")
        assert ibex_stocks_res.status_code == 200
        assert ibex_stocks_res.json()["count"] >= 33

        mk_res = await client.get("/api/v1/markets")
        assert mk_res.status_code == 200
        mk_body = mk_res.json()
        assert mk_body["stale"] is False
        assert len(mk_body["instruments"]) == 110
        # Binance batch tried primary then failed over cleanly to data-api.binance.vision
        assert binance_hosts == ["api.binance.com", "data-api.binance.vision"]


async def test_markets_summary_core_5_indices_and_binance_primary() -> None:
    yahoo_prices = {
        "^GSPC": (6084.5, 6053.3, "USD"),
        "^NDX": (21540.25, 21351.85, "USD"),
        "GC=F": (2710.0, 2700.0, "USD"),
        "SI=F": (31.85, 32.10, "USD"),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.binance.com" and request.url.path == "/api/v3/ticker/24hr":
            return httpx.Response(
                200,
                json={
                    "symbol": "BTCUSDT",
                    "lastPrice": "97420.50",
                    "priceChange": "2100.50",
                    "priceChangePercent": "2.20",
                },
            )
        if "finance.yahoo.com" in request.url.host:
            sym = request.url.path.rsplit("/", 1)[-1].replace("%5E", "^").replace("%3D", "=")
            price, prev, ccy = yahoo_prices[sym]
            return httpx.Response(
                200,
                json=_yahoo_chart_payload(
                    price, prev, [1796860800, 1796947200], currency=ccy, symbol=sym
                ),
            )
        return httpx.Response(404)

    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(handler),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.get("/api/v1/markets?symbols=US500,US100,XAUUSD,XAGUSD,BTCUSD")
        assert res.status_code == 200
        data = res.json()
        assert data["stale"] is False
        assert [item["symbol"] for item in data["instruments"]] == [
            "US500",
            "US100",
            "XAUUSD",
            "XAGUSD",
            "BTCUSD",
        ]
        assert data["instruments"][0]["upstream_symbol"] == "^GSPC"
        assert data["instruments"][0]["currency"] == "USD"
        assert data["instruments"][1]["upstream_symbol"] == "^NDX"
        btc = data["instruments"][-1]
        assert btc["provider"] == "binance"
        assert btc["upstream_symbol"] == "BTCUSDT"
        assert btc["price"] == 97420.50


async def test_binance_fallback_and_yahoo_crumb_retry_on_quotes() -> None:
    seen_crumb_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in ("api.binance.com", "data-api.binance.vision"):
            return httpx.Response(451, json={"msg": "Restricted location"})
        if request.url.host == "fc.yahoo.com":
            seen_crumb_paths.append("fc.yahoo.com")
            return httpx.Response(404, headers={"Set-Cookie": "A3=demo; Path=/"})
        if request.url.path == "/v1/test/getcrumb":
            seen_crumb_paths.append(request.url.path)
            return httpx.Response(200, text="testCrumb123")
        if request.url.path.startswith("/v8/finance/chart/"):
            if request.url.params.get("crumb") == "testCrumb123":
                return httpx.Response(
                    200,
                    json=_yahoo_chart_payload(96500.0, 95000.0, [1796860800, 1796947200]),
                )
            return httpx.Response(429)
        return httpx.Response(500)

    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(handler),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        markets = await client.get("/api/v1/markets?symbols=BTCUSD")
        assert markets.status_code == 200
        btc = next(i for i in markets.json()["instruments"] if i["symbol"] == "BTCUSD")
        assert btc["provider"] == "yahoo"
        assert btc["upstream_symbol"] == "BTC-USD"
        assert btc["price"] == 96500.0
        assert seen_crumb_paths == ["fc.yahoo.com", "/v1/test/getcrumb"]


async def test_candles_strictly_served_from_gcs_store_for_all_9_intervals() -> None:
    upstream_calls: list[str] = []
    synced_at = datetime.now(UTC) - timedelta(hours=2)
    snapshot = DailyHistorySnapshot(
        symbol="US500",
        provider="yahoo",
        upstream_symbol="^GSPC",
        synced_at=synced_at,
        candles=[
            Candle(
                time=_ts(1927, 12, 30), open=17.5, high=17.8, low=17.4, close=17.66, volume=10.0
            ),
            Candle(
                time=_ts(2024, 1, 2),
                open=4700.0,
                high=4760.0,
                low=4690.0,
                close=4742.0,
                volume=200.0,
            ),
            Candle(
                time=_ts(2026, 12, 7),
                open=6050.0,
                high=6080.0,
                low=6040.0,
                close=6070.0,
                volume=300.0,
            ),
            Candle(
                time=_ts(2026, 12, 10),
                open=6070.0,
                high=6095.0,
                low=6060.0,
                close=6084.5,
                volume=350.0,
            ),
        ],
    )
    payload_gz = gzip.compress(snapshot.model_dump_json().encode("utf-8"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in (
            "query1.finance.yahoo.com",
            "query2.finance.yahoo.com",
            "api.binance.com",
            "data-api.binance.vision",
        ):
            upstream_calls.append(str(request.url))
            return httpx.Response(500)
        if request.url.host == "metadata.google.internal":
            return httpx.Response(200, json={"access_token": "tok-1", "expires_in": 3600})
        if request.url.host == "storage.googleapis.com" and request.url.raw_path.startswith(
            b"/download/storage/v1/b/fractanomics-market-data-test/o/cert%2Fcandles%2F1D%2FUS500.json.gz"
        ):
            return httpx.Response(200, content=payload_gz)
        return httpx.Response(404)

    app = authenticate_test_app(
        create_app(
            settings=Settings(
                _env_file=None,
                app_env="cert",
                history_gcs_bucket="fractanomics-market-data-test",
                history_gcs_prefix="cert",
            ),
            http_client=_make_client(handler),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Default interval is 1D
        default_res = await client.get("/api/v1/markets/us500/candles")
        assert default_res.status_code == 200
        default_body = default_res.json()
        assert default_body["interval"] == "1D"
        assert default_body["upstream_symbol"] == "^GSPC"
        assert default_body["currency"] == "USD"
        assert default_body["stale"] is False
        assert len(default_body["candles"]) == 4

        # Every supported timeframe 1D..3Y resolves cleanly from cached 1D snapshot
        for tf in SUPPORTED_INTERVALS:
            tf_res = await client.get(f"/api/v1/markets/US500/candles?interval={tf}")
            assert tf_res.status_code == 200
            assert tf_res.json()["interval"] == tf

        # Rejected intraday intervals -> 422
        for legacy_tf in ("15m", "1H", "4H", "30m"):
            bad = await client.get(f"/api/v1/markets/US500/candles?interval={legacy_tf}")
            assert bad.status_code == 422

        # Zero live upstream calls occurred while serving chart endpoints
        assert upstream_calls == []


async def test_candles_errors_stale_snapshot_and_gzip_cors(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="test")
    # Save old snapshot (> 36h) for US100 with enough bars to trigger GZip (>1 KB)
    old_synced = datetime.now(UTC) - timedelta(hours=40)
    many_candles = [
        Candle(
            time=_ts(2020, 1, 1) + i * 86400,
            open=10000.0 + i,
            high=10020.0 + i,
            low=9990.0 + i,
            close=10010.0 + i,
            volume=5000.0,
        )
        for i in range(60)
    ]
    await store.save_daily(
        DailyHistorySnapshot(
            symbol="US100",
            provider="yahoo",
            upstream_symbol="^NDX",
            synced_at=old_synced,
            candles=many_candles,
        )
    )

    app = authenticate_test_app(
        create_app(
            settings=Settings(
                _env_file=None,
                app_env="test",
                cors_origins=["https://terminal.example.com"],
                history_stale_after_seconds=129600,
            ),
            http_client=_make_client(lambda _: httpx.Response(503)),
            candle_store=store,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Invalid/unknown symbol -> 404
        not_found = await client.get("/api/v1/markets/INVALID$SYMBOL/candles?interval=1D")
        assert not_found.status_code == 404

        # Missing snapshot for curated symbol -> 503 HISTORY_UNAVAILABLE
        missing = await client.get("/api/v1/markets/US500/candles?interval=1D")
        assert missing.status_code == 503
        assert missing.json()["detail"]["code"] == "HISTORY_UNAVAILABLE"

        # Old snapshot (>36h) -> 200 with stale=True + GZip + CORS header preserved
        stale_res = await client.get(
            "/api/v1/markets/US100/candles?interval=1D",
            headers={"Origin": "https://terminal.example.com", "Accept-Encoding": "gzip"},
        )
        assert stale_res.status_code == 200
        assert (
            stale_res.headers.get("access-control-allow-origin") == "https://terminal.example.com"
        )
        assert stale_res.headers.get("content-encoding") == "gzip"
        body = stale_res.json()
        assert body["stale"] is True
        assert body["warning"] is not None
        assert len(body["candles"]) == 60


async def test_markets_stale_on_error_http() -> None:
    fail_upstream = False

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_upstream:
            return httpx.Response(503)
        if request.url.path == "/api/v3/ticker/24hr":
            symbols_raw = request.url.params.get("symbols")
            if symbols_raw:
                syms = json.loads(symbols_raw)
                return httpx.Response(
                    200,
                    json=[
                        {
                            "symbol": s,
                            "lastPrice": "97000.00",
                            "priceChange": "500.00",
                            "priceChangePercent": "0.52",
                        }
                        for s in syms
                    ],
                )
            return httpx.Response(
                200,
                json={
                    "symbol": request.url.params.get("symbol", "BTCUSDT"),
                    "lastPrice": "97000.00",
                    "priceChange": "500.00",
                    "priceChangePercent": "0.52",
                },
            )
        if "finance.yahoo.com" in request.url.host:
            return httpx.Response(
                200,
                json=_yahoo_chart_payload(6000.0, 5980.0, [1796860800, 1796947200]),
            )
        return httpx.Response(500)

    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test", quote_ttl_seconds=0),
            http_client=_make_client(handler),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        first = await client.get("/api/v1/markets")
        assert first.status_code == 200
        assert first.json()["stale"] is False
        assert len(first.json()["instruments"]) == len(CORE_INSTRUMENTS)

        fail_upstream = True
        second = await client.get("/api/v1/markets")
        assert second.status_code == 200
        body = second.json()
        assert body["stale"] is True
        assert body["warning"] is not None
        assert len(body["instruments"]) == len(CORE_INSTRUMENTS)
        assert all(inst["stale"] is True for inst in body["instruments"])


async def test_candles_read_time_annotates_legacy_v1_snapshot(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="test")
    await store.save_daily(
        DailyHistorySnapshot(
            schema_version=1,
            symbol="US500",
            provider="yahoo",
            upstream_symbol="^GSPC",
            synced_at=datetime.now(UTC) - timedelta(hours=1),
            candles=[
                Candle(
                    time=_ts(1955, 1, 3),
                    open=35.5,
                    high=35.5,
                    low=35.5,
                    close=35.5,
                    volume=2_000_000.0,
                ),
                Candle(
                    time=_ts(2026, 12, 10),
                    open=6070.0,
                    high=6095.0,
                    low=6060.0,
                    close=6084.5,
                    volume=350.0,
                ),
            ],
        )
    )

    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(lambda _: httpx.Response(503)),
            candle_store=store,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.get("/api/v1/markets/US500/candles?interval=1D")
        assert res.status_code == 200
        candles = res.json()["candles"]
        assert candles[0]["flags"] == ["synthetic_ohlc"]
        assert candles[1]["flags"] == []


async def test_search_filtering_and_ondemand_lazy_cache_with_equity_allowed(tmp_path: Path) -> None:
    curated_store = LocalFileCandleStore(base_dir=tmp_path, prefix="cert", folder="candles/1D")
    ondemand_store = LocalFileCandleStore(
        base_dir=tmp_path, prefix="cert", folder="candles-ondemand/1D"
    )
    yahoo_chart_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/finance/search":
            return httpx.Response(
                200,
                json={
                    "quotes": [
                        {
                            "symbol": "MC.PA",
                            "shortname": "LVMH Moet Hennessy",
                            "quoteType": "EQUITY",
                            "exchange": "PAR",
                        },
                        {
                            "symbol": "EURUSD=X",
                            "shortname": "EUR/USD",
                            "quoteType": "CURRENCY",
                            "exchange": "CCY",
                        },
                        {
                            "symbol": "ARGT",
                            "longname": "Global X MSCI Argentina ETF",
                            "quoteType": "ETF",
                            "exchDisp": "NYSE Arca",
                        },
                        {
                            "symbol": "^IBEX",
                            "shortname": "IBEX 35",
                            "quoteType": "INDEX",
                            "exchDisp": "MCE",
                        },
                        {
                            "symbol": "AAPL",
                            "shortname": "Apple Inc.",
                            "quoteType": "EQUITY",
                            "exchange": "NMS",
                        },
                    ]
                },
            )
        if request.url.path == "/api/v3/exchangeInfo":
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "ARGTUSDT",
                            "baseAsset": "ARGT",
                            "quoteAsset": "USDT",
                            "status": "TRADING",
                        },
                        {
                            "symbol": "PEPEUSDT",
                            "baseAsset": "PEPE",
                            "quoteAsset": "USDT",
                            "status": "TRADING",
                        },
                        {
                            "symbol": "USDCUSDT",
                            "baseAsset": "USDC",
                            "quoteAsset": "USDT",
                            "status": "TRADING",
                        },
                    ]
                },
            )
        if request.url.path.startswith("/v8/finance/chart/"):
            sym = request.url.path.rsplit("/", 1)[-1]
            yahoo_chart_calls.append(sym)
            if sym == "EURUSD%3DX" or sym == "EURUSD=X":
                return httpx.Response(
                    200,
                    json=_yahoo_chart_payload(
                        1.08,
                        1.07,
                        [_ts(2026, 12, 10)],
                        instrument_type="CURRENCY",
                        symbol="EURUSD=X",
                    ),
                )
            if sym == "AAPL":
                return httpx.Response(
                    200,
                    json=_yahoo_chart_payload(
                        230.0,
                        228.0,
                        [_ts(2026, 12, 9), _ts(2026, 12, 10)],
                        instrument_type="EQUITY",
                        symbol="AAPL",
                    ),
                )
            if sym == "SXR8.DE":
                return httpx.Response(
                    200,
                    json=_yahoo_chart_payload(
                        618.2,
                        614.0,
                        [_ts(2026, 12, 9), _ts(2026, 12, 10)],
                        instrument_type="ETF",
                        currency="EUR",
                        symbol="SXR8.DE",
                        long_name="iShares Core S&P 500 UCITS ETF EUR",
                    ),
                )
        return httpx.Response(404)

    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(handler),
            candle_store=curated_store,
            ondemand_candle_store=ondemand_store,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. Search allows non-curated EQUITY (MC.PA), omits CURRENCY (EURUSD=X),
        #    and deduplicates curated ^IBEX and AAPL.
        search_res = await client.get("/api/v1/markets/search?q=ARGT")
        assert search_res.status_code == 200
        symbols = [item["symbol"] for item in search_res.json()["results"]]
        assert "MC.PA" in symbols
        assert "EURUSD=X" not in symbols
        assert "ARGT" in symbols
        assert "^IBEX" not in symbols
        assert "AAPL" not in symbols

        pepe_res = await client.get("/api/v1/markets/search?q=PEPE")
        assert pepe_res.status_code == 200
        assert any(
            item["symbol"] == "PEPEUSD" and item["provider"] == "binance"
            for item in pepe_res.json()["results"]
        )

        # 2. Disallowed CURRENCY direct URL is still blocked with 404 SYMBOL_NOT_FOUND
        fx_res = await client.get("/api/v1/markets/EURUSD=X/candles?interval=1D")
        assert fx_res.status_code == 404

        # 3. Curated stock (AAPL) not yet in candles/1D/ falls back seamlessly to on-demand
        #    without calling 5d meta resolution (only 1 chart call for full 1D).
        calls_before_aapl = len(yahoo_chart_calls)
        aapl_res = await client.get("/api/v1/markets/AAPL/candles?interval=1D")
        assert aapl_res.status_code == 200
        assert len(aapl_res.json()["candles"]) == 2
        assert len(yahoo_chart_calls) - calls_before_aapl == 1
        assert await ondemand_store.load_daily("AAPL") is not None

        # 4. Valid on-demand ETF loads lazily, persists to store, and caches subsequent reads
        etf_res = await client.get("/api/v1/markets/SXR8.DE/candles?interval=1D")
        assert etf_res.status_code == 200
        etf_body = etf_res.json()
        assert etf_body["symbol"] == "SXR8.DE"
        assert etf_body["currency"] == "EUR"
        assert len(etf_body["candles"]) == 2
        stored = await ondemand_store.load_daily("SXR8.DE")
        assert stored is not None
        assert stored.currency == "EUR"

        calls_before_hit = len(yahoo_chart_calls)
        etf_res_2 = await client.get("/api/v1/markets/SXR8.DE/candles?interval=1W")
        assert etf_res_2.status_code == 200
        assert len(yahoo_chart_calls) == calls_before_hit


async def test_gbp_pence_normalization_without_double_division() -> None:
    from app.providers.yahoo import YahooFinanceProvider

    def handler(request: httpx.Request) -> httpx.Response:
        sym = request.url.path.rsplit("/", 1)[-1]
        if sym == "AZN.L":
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {
                                    "symbol": "AZN.L",
                                    "currency": "GBp",
                                    "instrumentType": "EQUITY",
                                    "regularMarketPrice": 11500.0,
                                    "previousClose": 11400.0,
                                    "longName": "AstraZeneca PLC",
                                },
                                "timestamp": [_ts(2026, 12, 9), _ts(2026, 12, 10)],
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [11350.0, 11420.0],
                                            "high": [11450.0, 11520.0],
                                            "low": [11300.0, 11400.0],
                                            "close": [11400.0, 11500.0],
                                            "volume": [1000000, 1200000],
                                        }
                                    ]
                                },
                            }
                        ],
                        "error": None,
                    }
                },
            )
        if sym == "FALLBACK.L":
            # Missing regularMarketPrice/previousClose forces fallback to scaled candles.
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {
                                    "symbol": "FALLBACK.L",
                                    "currency": "GBX",
                                    "instrumentType": "EQUITY",
                                },
                                "timestamp": [_ts(2026, 12, 9), _ts(2026, 12, 10)],
                                "indicators": {
                                    "quote": [
                                        {
                                            "open": [500.0, 510.0],
                                            "high": [510.0, 520.0],
                                            "low": [490.0, 505.0],
                                            "close": [500.0, 520.0],
                                            "volume": [50000, 60000],
                                        }
                                    ]
                                },
                            }
                        ],
                        "error": None,
                    }
                },
            )
        if sym == "ZC%3DF" or sym == "ZC=F":
            return httpx.Response(
                200,
                json=_yahoo_chart_payload(450.0, 445.0, [_ts(2026, 12, 10)], currency="USX"),
            )
        return httpx.Response(404)

    async with _make_client(handler) as client:
        provider = YahooFinanceProvider(client=client)
        quote = await provider.fetch_quote("AZN.L")
        assert quote.currency == "GBP"
        assert quote.price == 115.0
        assert quote.change == 1.0

        candles = await provider.fetch_daily_candles("AZN.L", full_history=True)
        assert candles[-1].close == 115.0
        assert candles[-1].volume == 1200000

        fb_quote = await provider.fetch_quote("FALLBACK.L")
        assert fb_quote.currency == "GBP"
        assert fb_quote.price == 5.20
        assert abs(fb_quote.change - 0.20) < 1e-9

        meta = await provider.resolve_instrument_meta("AZN.L")
        assert meta.currency == "GBP"
        assert meta.asset_class == "equity"
        assert meta.group == "stocks"
        assert meta.decimals == 2

        corn = await provider.fetch_quote("ZC=F")
        assert corn.currency == "USX"
        assert corn.price == 450.0
