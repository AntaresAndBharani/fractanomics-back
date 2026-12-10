from __future__ import annotations

from collections.abc import Callable

import httpx

from app.config import Settings
from app.main import create_app


def _yahoo_chart_payload(
    price: float,
    prev_close: float,
    timestamps: list[int],
    include_null_bar: bool = False,
) -> dict[str, object]:
    opens = [price - 5.0 + idx for idx in range(len(timestamps))]
    highs = [price + 4.0 + idx for idx in range(len(timestamps))]
    lows = [price - 8.0 + idx for idx in range(len(timestamps))]
    closes = [price - 1.0 + idx for idx in range(len(timestamps))]
    volumes: list[float | None] = [1000.0 + idx * 100 for idx in range(len(timestamps))]

    if include_null_bar and len(timestamps) >= 2:
        closes[0] = None  # type: ignore[call-overload]
        volumes[-1] = None

    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "regularMarketPrice": price,
                        "previousClose": prev_close,
                        "chartPreviousClose": prev_close - 10.0,
                    },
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
    app = create_app(
        settings=Settings(app_env="test"),
        http_client=_make_client(lambda _: httpx.Response(200, json={})),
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


async def test_markets_summary_core_5_and_binance_primary() -> None:
    yahoo_prices = {
        "ES=F": (6080.0, 6040.0),
        "NQ=F": (21500.0, 21300.0),
        "GC=F": (2710.0, 2700.0),
        "SI=F": (31.85, 32.10),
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
            sym = request.url.path.rsplit("/", 1)[-1].replace("%3D", "=")
            price, prev = yahoo_prices[sym]
            return httpx.Response(
                200,
                json=_yahoo_chart_payload(price, prev, [1796860800, 1796947200]),
            )
        return httpx.Response(404)

    app = create_app(settings=Settings(app_env="test"), http_client=_make_client(handler))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.get("/api/v1/markets")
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
        btc = data["instruments"][-1]
        assert btc["provider"] == "binance"
        assert btc["upstream_symbol"] == "BTCUSDT"
        assert btc["price"] == 97420.50


async def test_binance_fallback_to_yahoo_on_geo_block() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.binance.com":
            return httpx.Response(451, json={"msg": "Restricted location"})
        if "finance.yahoo.com" in request.url.host:
            return httpx.Response(
                200,
                json=_yahoo_chart_payload(
                    96500.0,
                    95000.0,
                    [1796860800, 1796864400, 1796868000],
                ),
            )
        return httpx.Response(500)

    app = create_app(settings=Settings(app_env="test"), http_client=_make_client(handler))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        markets = await client.get("/api/v1/markets")
        assert markets.status_code == 200
        btc = next(i for i in markets.json()["instruments"] if i["symbol"] == "BTCUSD")
        assert btc["provider"] == "yahoo"
        assert btc["upstream_symbol"] == "BTC-USD"
        assert btc["price"] == 96500.0

        candles = await client.get("/api/v1/markets/BTCUSD/candles?interval=1H")
        assert candles.status_code == 200
        c_data = candles.json()
        assert c_data["provider"] == "yahoo"
        assert c_data["upstream_symbol"] == "BTC-USD"
        assert len(c_data["candles"]) == 3


async def test_candles_4h_resampling_and_host_failover() -> None:
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "query1.finance.yahoo.com":
            return httpx.Response(429)
        if request.url.host == "query2.finance.yahoo.com":
            assert request.url.params["interval"] == "60m"
            assert request.url.params["range"] == "3mo"
            t0 = 1796860800
            return httpx.Response(
                200,
                json=_yahoo_chart_payload(
                    6084.5,
                    6050.0,
                    [t0, t0 + 3600, t0 + 7200, t0 + 14400, t0 + 18000],
                    include_null_bar=True,
                ),
            )
        return httpx.Response(500)

    app = create_app(settings=Settings(app_env="test"), http_client=_make_client(handler))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.get("/api/v1/markets/us500/candles?interval=4H")
        assert res.status_code == 200
        body = res.json()
        assert body["symbol"] == "US500"
        assert body["interval"] == "4H"
        assert body["provider"] == "yahoo"
        assert len(body["candles"]) == 2
        assert seen_hosts == ["query1.finance.yahoo.com", "query2.finance.yahoo.com"]


async def test_stale_fallback_and_error_responses() -> None:
    fail_upstream = False

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_upstream:
            return httpx.Response(503)
        if request.url.host == "api.binance.com":
            return httpx.Response(
                200,
                json=[
                    [1796860800000, "97000", "97500", "96800", "97400", "120.5"],
                ],
            )
        return httpx.Response(500)

    app = create_app(
        settings=Settings(app_env="test", quote_ttl_seconds=0),
        http_client=_make_client(handler),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Unknown symbol -> 404
        not_found = await client.get("/api/v1/markets/DOGEUSD/candles?interval=1H")
        assert not_found.status_code == 404

        # Invalid interval -> 422
        invalid_iv = await client.get("/api/v1/markets/BTCUSD/candles?interval=30m")
        assert invalid_iv.status_code == 422

        # Cold-cache upstream failure -> 503
        fail_upstream = True
        cold_fail = await client.get("/api/v1/markets/US500/candles?interval=1D")
        assert cold_fail.status_code == 503

        # Warm BTCUSD cache
        fail_upstream = False
        ok = await client.get("/api/v1/markets/BTCUSD/candles?interval=15m")
        assert ok.status_code == 200
        assert ok.json()["stale"] is False
        assert len(ok.json()["candles"]) == 1


async def test_markets_stale_on_error_http() -> None:
    fail_upstream = False

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_upstream:
            return httpx.Response(503)
        if request.url.host == "api.binance.com" and request.url.path == "/api/v3/ticker/24hr":
            return httpx.Response(
                200,
                json={
                    "symbol": "BTCUSDT",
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

    app = create_app(
        settings=Settings(app_env="test", quote_ttl_seconds=0),
        http_client=_make_client(handler),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        first = await client.get("/api/v1/markets")
        assert first.status_code == 200
        assert first.json()["stale"] is False
        assert len(first.json()["instruments"]) == 5

        fail_upstream = True
        second = await client.get("/api/v1/markets")
        assert second.status_code == 200
        body = second.json()
        assert body["stale"] is True
        assert body["warning"] is not None
        assert len(body["instruments"]) == 5
        assert all(inst["stale"] is True for inst in body["instruments"])


async def test_yahoo_crumb_fallback_on_429() -> None:
    seen_crumb_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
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
                    json=_yahoo_chart_payload(6090.0, 6050.0, [1796860800, 1796864400]),
                )
            return httpx.Response(429)
        return httpx.Response(500)

    app = create_app(settings=Settings(app_env="test"), http_client=_make_client(handler))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.get("/api/v1/markets/US500/candles?interval=1H")
        assert res.status_code == 200
        body = res.json()
        assert body["symbol"] == "US500"
        assert len(body["candles"]) == 2
        assert seen_crumb_paths == ["fc.yahoo.com", "/v1/test/getcrumb"]
