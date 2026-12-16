from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.models import PortfolioDocument, PortfolioInterval, PortfolioStrategyParams
from app.storage import (
    GcsPortfolioStore,
    LocalFilePortfolioStore,
    NullPortfolioStore,
    PortfolioConflictError,
    PortfolioStoreError,
    build_portfolio_store,
)


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _sample_doc(symbol: str = "US500", alloc: float = 1000.0) -> PortfolioDocument:
    now = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    return PortfolioDocument(
        updated_at=now,
        intervals=[
            PortfolioInterval(
                interval_id="iv-1",
                symbol=symbol,
                strategy_id="norm200_1s",
                strategy_params=PortfolioStrategyParams(
                    allocation=alloc,
                    fee_pct=0.05,
                    sl_pct=50.0,
                    time_stop_bars=252,
                    re_arm_depth=1.5,
                ),
                added_at="2026-08-10",
                removed_at=None,
                status="ACTIVE",
                exit_price_override=None,
                created_at=now,
                updated_at=now,
            )
        ],
    )


async def test_null_portfolio_store_raises_on_load_and_save() -> None:
    store = NullPortfolioStore()
    key_hash = "a" * 64
    with pytest.raises(PortfolioStoreError, match="No persistent portfolio store"):
        await store.load(key_hash)
    with pytest.raises(PortfolioStoreError, match="No persistent portfolio store"):
        await store.save(key_hash, _sample_doc(), "0")


async def test_local_file_portfolio_store_cas_and_concurrency(tmp_path: Path) -> None:
    store = LocalFilePortfolioStore(base_dir=tmp_path, prefix="local")
    key_hash = "b" * 64
    assert await store.load(key_hash) is None

    # Creating with non-zero generation fails conflict check
    with pytest.raises(PortfolioConflictError, match="expected If-Match '0'"):
        await store.save(key_hash, _sample_doc(), "1")

    created = await store.save(key_hash, _sample_doc(alloc=1000.0), "0")
    assert created.version == "1"
    expected_path = tmp_path / "local" / "portfolios" / f"{key_hash}.json"
    assert expected_path.exists()

    loaded = await store.load(key_hash)
    assert loaded is not None
    assert loaded.version == "1"
    assert loaded.document.intervals[0].strategy_params.allocation == 1000.0

    # Concurrent updates at version "1": exactly one succeeds, one conflicts
    results = await asyncio.gather(
        store.save(key_hash, _sample_doc(alloc=1500.0), "1"),
        store.save(key_hash, _sample_doc(alloc=2000.0), "1"),
        return_exceptions=True,
    )
    successes = [r for r in results if not isinstance(r, BaseException)]
    conflicts = [r for r in results if isinstance(r, PortfolioConflictError)]
    assert len(successes) == 1
    assert successes[0].version == "2"
    assert len(conflicts) == 1

    # Corrupt file surfaces PortfolioStoreError
    expected_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(PortfolioStoreError, match="Failed reading local portfolio"):
        await store.load(key_hash)


async def test_gcs_portfolio_store_roundtrip_cas_401_and_412() -> None:
    clock = FakeClock()
    key_hash = "c" * 64
    objects: dict[str, tuple[str, bytes]] = {}
    generation_seq = 100
    token_calls = 0
    reject_next_token = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal generation_seq, token_calls, reject_next_token
        if request.url.host == "metadata.google.internal":
            token_calls += 1
            return httpx.Response(
                200,
                json={"access_token": f"tok-{token_calls}", "expires_in": 300},
            )
        if request.url.host == "storage.googleapis.com":
            auth = request.headers.get("Authorization")
            if reject_next_token:
                reject_next_token = False
                return httpx.Response(401, json={"error": "expired"})
            assert auth == f"Bearer tok-{token_calls}"

            if request.method == "POST" and request.url.path.startswith("/upload/storage/v1/b/"):
                assert b"%2F" in request.url.raw_path
                name = request.url.params["name"]
                expected_gen = request.url.params["ifGenerationMatch"]
                current_gen = objects[name][0] if name in objects else "0"
                if expected_gen != current_gen:
                    return httpx.Response(412, json={"error": "Precondition Failed"})
                generation_seq += 1
                new_gen = str(generation_seq)
                objects[name] = (new_gen, request.content)
                return httpx.Response(200, json={"name": name, "generation": new_gen})

            if request.method == "GET" and request.url.path.startswith("/download/storage/v1/b/"):
                assert b"%2F" in request.url.raw_path
                obj_name = request.url.path.split("/o/", 1)[1].replace("%2F", "/")
                if obj_name not in objects:
                    return httpx.Response(404, text=f"No such object: {obj_name}")
                gen, body = objects[obj_name]
                return httpx.Response(200, content=body, headers={"x-goog-generation": gen})

        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        store = GcsPortfolioStore(
            client=client,
            bucket="fractanomics-market-data-test",
            prefix="cert",
            clock=clock,
        )
        assert await store.load(key_hash) is None

        created = await store.save(key_hash, _sample_doc(alloc=1000.0), "0")
        assert created.version == "101"
        assert f"cert/portfolios/{key_hash}.json" in objects

        loaded = await store.load(key_hash)
        assert loaded is not None
        assert loaded.version == "101"
        assert loaded.document.intervals[0].symbol == "US500"

        # 412 mismatch translates to PortfolioConflictError
        with pytest.raises(PortfolioConflictError, match="updated concurrently"):
            await store.save(key_hash, _sample_doc(alloc=2000.0), "99")

        # 401 refresh retry on save succeeds safely thanks to ifGenerationMatch
        reject_next_token = True
        updated = await store.save(key_hash, _sample_doc(alloc=2500.0), "101")
        assert updated.version == "102"
        assert token_calls == 2


async def test_gcs_portfolio_store_error_guards() -> None:
    def missing_gen_handler(request: httpx.Request) -> httpx.Response:
        if "missing_gen" in request.url.path:
            return httpx.Response(200, content=_sample_doc().model_dump_json().encode("utf-8"))
        if "bucket_404" in request.url.path:
            return httpx.Response(404, text="The specified bucket does not exist.")
        return httpx.Response(404, text="No such object: test/portfolios/missing.json")

    async with httpx.AsyncClient(transport=httpx.MockTransport(missing_gen_handler)) as client:
        store = GcsPortfolioStore(
            client=client,
            bucket="test-bucket",
            prefix="cert",
            access_token="static-tok",
        )
        with pytest.raises(PortfolioStoreError, match="x-goog-generation"):
            await store.load("missing_gen" + "0" * 53)
        with pytest.raises(PortfolioStoreError, match="HTTP 404.*bucket"):
            await store.load("bucket_404" + "0" * 54)
        assert await store.load("d" * 64) is None


async def test_build_portfolio_store_selection_and_overrides(tmp_path: Path) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as c:
        assert isinstance(build_portfolio_store(Settings(_env_file=None), c), NullPortfolioStore)

        local_fallback = build_portfolio_store(
            Settings(_env_file=None, history_local_dir=str(tmp_path), history_gcs_prefix="local"),
            c,
        )
        assert isinstance(local_fallback, LocalFilePortfolioStore)

        gcs_override = build_portfolio_store(
            Settings(
                _env_file=None,
                history_local_dir=str(tmp_path),
                portfolio_gcs_bucket="pf-bucket",
                portfolio_gcs_prefix="pr-previews/pr-12",
            ),
            c,
        )
        assert isinstance(gcs_override, GcsPortfolioStore)
        assert gcs_override._bucket == "pf-bucket"  # noqa: SLF001
        assert gcs_override._prefix == "pr-previews/pr-12"  # noqa: SLF001
