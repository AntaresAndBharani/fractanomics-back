from __future__ import annotations

import gzip
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.models import Candle, DailyHistorySnapshot
from app.storage import (
    CandleStoreError,
    GcsCandleStore,
    LocalFileCandleStore,
    NullCandleStore,
    build_candle_store,
)


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _sample_snapshot(symbol: str = "US500") -> DailyHistorySnapshot:
    return DailyHistorySnapshot(
        symbol=symbol,
        provider="yahoo",
        upstream_symbol="^GSPC",
        synced_at=datetime(2026, 12, 10, 0, 15, 0, tzinfo=UTC),
        candles=[
            Candle(time=-1325635200, open=17.5, high=17.8, low=17.4, close=17.66, volume=100.0),
            Candle(
                time=1796860800, open=6050.0, high=6090.0, low=6040.0, close=6084.5, volume=200.0
            ),
        ],
    )


async def test_null_candle_store() -> None:
    store = NullCandleStore()
    assert await store.load_daily("US500") is None
    with pytest.raises(CandleStoreError, match="No persistent 1D candle store"):
        await store.save_daily(_sample_snapshot())


async def test_local_file_candle_store_roundtrip(tmp_path: Path) -> None:
    store = LocalFileCandleStore(base_dir=tmp_path, prefix="local")
    assert await store.load_daily("US500") is None

    snap = _sample_snapshot("US500")
    await store.save_daily(snap)

    expected_file = tmp_path / "local" / "candles" / "1D" / "US500.json.gz"
    assert expected_file.exists()
    raw = expected_file.read_bytes()
    assert raw[:2] == b"\x1f\x8b"

    loaded = await store.load_daily("us500")
    assert loaded == snap


async def test_gcs_candle_store_token_cache_gzip_roundtrip_and_401_retry() -> None:
    clock = FakeClock()
    objects: dict[str, bytes] = {}
    token_calls = 0
    reject_first_token = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, reject_first_token
        if request.url.host == "metadata.google.internal":
            assert request.headers.get("Metadata-Flavor") == "Google"
            token_calls += 1
            return httpx.Response(
                200,
                json={"access_token": f"tok-{token_calls}", "expires_in": 300},
            )
        if request.url.host == "storage.googleapis.com":
            auth = request.headers.get("Authorization")
            if reject_first_token and auth == "Bearer tok-1":
                reject_first_token = False
                return httpx.Response(401, json={"error": "expired"})
            assert auth == f"Bearer tok-{token_calls}"

            if request.method == "POST" and request.url.path.startswith("/upload/storage/v1/b/"):
                name = request.url.params["name"]
                objects[name] = request.content
                return httpx.Response(200, json={"name": name})

            if request.method == "GET" and request.url.path.startswith("/download/storage/v1/b/"):
                assert b"%2F" in request.url.raw_path
                obj_name = request.url.path.split("/o/", 1)[1]
                decoded_name = obj_name.replace("%2F", "/")
                if decoded_name not in objects:
                    return httpx.Response(404, text=f"No such object: {decoded_name}")
                return httpx.Response(200, content=objects[decoded_name])
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        store = GcsCandleStore(
            client=client,
            bucket="fractanomics-market-data-test",
            prefix="cert",
            clock=clock,
        )
        assert await store.load_daily("US500") is None
        assert token_calls == 1

        snap = _sample_snapshot("US500")
        await store.save_daily(snap)
        assert "cert/candles/1D/US500.json.gz" in objects
        assert token_calls == 1  # cached

        loaded = await store.load_daily("US500")
        assert loaded == snap
        assert token_calls == 1

        # Advance past refresh margin (300 - 60 = 240s) -> token refreshes automatically
        clock.advance(250)
        loaded_again = await store.load_daily("US500")
        assert loaded_again == snap
        assert token_calls == 2

        # Simulate unexpected 401 -> forces immediate metadata token refresh
        objects["cert/candles/1D/XAUUSD.json.gz"] = gzip.compress(
            _sample_snapshot("XAUUSD").model_dump_json().encode("utf-8")
        )
        reject_first_token = True
        token_calls = 0
        # Force cached token back to tok-1
        store._cached_token = "tok-1"  # noqa: SLF001
        store._token_expires_at = clock() + 300  # noqa: SLF001
        xau = await store.load_daily("XAUUSD")
        assert xau is not None
        assert xau.symbol == "XAUUSD"
        assert token_calls == 1


async def test_gcs_candle_store_error_propagation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "metadata.google.internal":
            return httpx.Response(500)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        store = GcsCandleStore(client=client, bucket="test-bucket", prefix="cert")
        with pytest.raises(CandleStoreError, match="metadata server returned HTTP 500"):
            await store.load_daily("US500")

        store_with_tok = GcsCandleStore(
            client=client,
            bucket="test-bucket",
            prefix="cert",
            access_token="static-tok",
        )
        with pytest.raises(CandleStoreError, match="HTTP 500"):
            await store_with_tok.save_daily(_sample_snapshot())

    def bucket_404_handler(request: httpx.Request) -> httpx.Response:
        if "US100" in request.url.path:
            return httpx.Response(
                404, text="<!DOCTYPE html><html><body>404 Not Found</body></html>"
            )
        if "XAUUSD" in request.url.path:
            return httpx.Response(
                404, text="No such object: test-bucket/cert/candles/1D/XAUUSD.json.gz"
            )
        return httpx.Response(404, text="The specified bucket does not exist.")

    async with httpx.AsyncClient(transport=httpx.MockTransport(bucket_404_handler)) as client:
        store_bucket_missing = GcsCandleStore(
            client=client,
            bucket="test-bucket",
            prefix="cert",
            access_token="static-tok",
        )
        with pytest.raises(CandleStoreError, match="HTTP 404.*bucket"):
            await store_bucket_missing.load_daily("US500")
        with pytest.raises(CandleStoreError, match="HTTP 404.*html"):
            await store_bucket_missing.load_daily("US100")
        # Bucket name containing 'bucket' must still return None on genuine No such object 404
        assert await store_bucket_missing.load_daily("XAUUSD") is None


async def test_build_candle_store_selection(tmp_path: Path) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as c:
        assert isinstance(build_candle_store(Settings(_env_file=None), c), NullCandleStore)
        assert isinstance(
            build_candle_store(Settings(_env_file=None, history_local_dir=str(tmp_path)), c),
            LocalFileCandleStore,
        )
        assert isinstance(
            build_candle_store(
                Settings(
                    _env_file=None,
                    history_gcs_bucket="my-bucket",
                    history_local_dir=str(tmp_path),
                ),
                c,
            ),
            GcsCandleStore,
        )
