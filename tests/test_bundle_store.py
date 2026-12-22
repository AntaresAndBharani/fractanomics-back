from __future__ import annotations

import gzip
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.storage.bundle_store import (
    BundleStoreError,
    GcsBundleStore,
    LocalFileBundleStore,
    NullBundleStore,
    _bundle_object_key,
    build_bundle_store,
)


def test_bundle_object_key_validation_and_sanitization() -> None:
    assert _bundle_object_key("cert", "index:US500") == (
        "cert/candles-ondemand/bundles/1D/index__US500.json.gz"
    )
    assert _bundle_object_key("prod/", "tab:crypto_etfs") == (
        "prod/candles-ondemand/bundles/1D/tab__crypto_etfs.json.gz"
    )
    assert _bundle_object_key("", "index:IBEX35") == (
        "candles-ondemand/bundles/1D/index__IBEX35.json.gz"
    )
    assert _bundle_object_key("cert", "index:US500__p0of7") == (
        "cert/candles-ondemand/bundles/1D/index__US500__p0of7.json.gz"
    )

    for bad in ("../evil", "index:US500/../../etc", "tab:UPPER", "unknown:foo", "index:"):
        with pytest.raises(ValueError):
            _bundle_object_key("cert", bad)


@pytest.mark.asyncio
async def test_null_bundle_store() -> None:
    store = NullBundleStore()
    assert await store.load_bundle("index:US500") is None
    with pytest.raises(BundleStoreError):
        await store.save_bundle("index:US500", b"abc", datetime.now(UTC))


@pytest.mark.asyncio
async def test_local_file_bundle_store_round_trip(tmp_path: Path) -> None:
    store = LocalFileBundleStore(base_dir=tmp_path, prefix="local")
    assert await store.load_bundle("index:IBEX35") is None

    payload_gz = gzip.compress(b'{"hello":"world"}')
    built_at = datetime(2026, 12, 22, 3, 0, 0, tzinfo=UTC)
    saved = await store.save_bundle("index:IBEX35", payload_gz, built_at)
    assert saved.payload_gz == payload_gz
    assert saved.etag.startswith('"') and saved.etag.endswith('"')

    loaded = await store.load_bundle("index:IBEX35")
    assert loaded is not None
    assert loaded.payload_gz == payload_gz
    assert loaded.etag == saved.etag
    assert int(loaded.updated_at.timestamp()) == int(built_at.timestamp())


@pytest.mark.asyncio
async def test_gcs_bundle_store_round_trip_and_404() -> None:
    payload_gz = gzip.compress(b'{"assets":{}}')
    built_at = datetime(2026, 12, 22, 4, 15, 0, tzinfo=UTC)
    seen_requests: list[httpx.Request] = []
    state: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.method == "POST":
            assert request.headers["content-type"] == "application/octet-stream"
            assert request.headers["authorization"] == "Bearer test-token"
            state["blob"] = request.content
            return httpx.Response(
                200,
                json={
                    "etag": "gen-42",
                    "updated": built_at.isoformat().replace("+00:00", "Z"),
                },
            )
        if request.method == "GET":
            assert request.headers["accept-encoding"] == "identity"
            if "blob" not in state:
                return httpx.Response(404, text="No such object")
            return httpx.Response(
                200,
                content=state["blob"],
                headers={
                    "ETag": '"gen-42"',
                    "Last-Modified": "Tue, 22 Dec 2026 04:15:00 GMT",
                },
            )
        return httpx.Response(405)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        store = GcsBundleStore(
            client=client,
            bucket="my-bucket",
            prefix="pr-previews/pr-7",
            access_token="test-token",
        )
        assert await store.load_bundle("tab:indices") is None

        saved = await store.save_bundle("tab:indices", payload_gz, built_at)
        assert saved.etag == '"gen-42"'
        assert saved.updated_at == built_at

        loaded = await store.load_bundle("tab:indices")
        assert loaded is not None
        assert loaded.payload_gz == payload_gz
        assert loaded.etag == '"gen-42"'
        assert loaded.updated_at == built_at
        assert "pr-previews%2Fpr-7%2Fcandles-ondemand%2Fbundles%2F1D%2Ftab__indices.json.gz" in str(
            seen_requests[0].url
        )


def test_build_bundle_store_selection(tmp_path: Path) -> None:
    client = httpx.AsyncClient()
    assert isinstance(build_bundle_store(Settings(), client), NullBundleStore)
    assert isinstance(
        build_bundle_store(
            Settings(history_local_dir=str(tmp_path), ondemand_gcs_prefix="pr-previews/pr-1"),
            client,
        ),
        LocalFileBundleStore,
    )
    assert isinstance(
        build_bundle_store(
            Settings(
                history_gcs_bucket="bucket-x",
                history_gcs_prefix="cert",
                ondemand_gcs_prefix="pr-previews/pr-1",
            ),
            client,
        ),
        GcsBundleStore,
    )
