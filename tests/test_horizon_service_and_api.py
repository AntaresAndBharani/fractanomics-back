from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.models import Candle, DailyHistorySnapshot
from app.storage.candle_store import NullCandleStore
from app.storage.horizon_store import LocalFileHorizonStore
from tests.auth_helpers import authenticate_test_app

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "norm200_golden.json"


class _FakeCandleStore(NullCandleStore):
    def __init__(self, snapshots: dict[str, DailyHistorySnapshot]) -> None:
        self._snapshots = snapshots
        self.read_counts: dict[str, int] = {}

    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        self.read_counts[symbol] = self.read_counts.get(symbol, 0) + 1
        return self._snapshots.get(symbol)


def _make_snapshot(symbol: str, currency: str, candles: list[Candle]) -> DailyHistorySnapshot:
    return DailyHistorySnapshot(
        symbol=symbol,
        provider="yahoo",
        upstream_symbol=symbol,
        synced_at=datetime(2026, 12, 22, 1, 0, tzinfo=UTC),
        candles=candles,
        currency=currency,
    )


def _parse_ndjson(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.mark.asyncio
async def test_stream_horizons_ndjson_headers_cors_and_cache(tmp_path: Path) -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    wave_candles = [Candle.model_validate(c) for c in fixture["cases"][0]["candles"]]
    crash_candles = [Candle.model_validate(c) for c in fixture["cases"][2]["candles"]]

    store = _FakeCandleStore(
        {
            "AAPL": _make_snapshot("AAPL", "USD", wave_candles),
            "SAN.MC": _make_snapshot("SAN.MC", "EUR", crash_candles),
        }
    )
    h_store = LocalFileHorizonStore(base_dir=tmp_path, prefix="test")
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test"),
            candle_store=store,
            ondemand_candle_store=store,
            horizon_store=h_store,
        )
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Verify CORS preflight allows POST
        preflight = await client.options(
            "/api/v1/strategies/buy-hold-horizons/stream",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert preflight.status_code == 200
        assert "POST" in preflight.headers.get("access-control-allow-methods", "")

        req_body = {
            "strategy_id": "norm200_1s",
            "scope_kind": "watchlist",
            "scope_id": "wl-mixed",
            "symbols": ["AAPL", "SAN.MC"],
            "excluded_symbols": [],
            "params": {
                "allocation": 100,
                "fee_pct": 0,
                "sl_pct": 50,
                "time_stop_bars": 252,
                "re_arm_depth": 1.5,
            },
        }
        # First call: Accept-Encoding gzip must NOT compress /stream NDJSON
        resp = await client.post(
            "/api/v1/strategies/buy-hold-horizons/stream",
            json=req_body,
            headers={"Accept-Encoding": "gzip"},
        )
        assert resp.status_code == 200
        assert resp.headers.get("content-type", "").startswith("application/x-ndjson")
        assert resp.headers.get("content-encoding") is None
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("x-accel-buffering") == "no"

        frames = _parse_ndjson(resp.text)
        assert frames[0]["type"] == "meta"
        assert frames[0]["is_multi_currency"] is True
        assert frames[0]["currency_code"] == "NOM"
        assert frames[0]["cache_hit"] is False
        horizon_frames = [f["horizon"] for f in frames if f["type"] == "horizon"]
        assert len(horizon_frames) == 7
        assert [h["horizon_id"] for h in horizon_frames] == [
            "ytd",
            "y1",
            "y2",
            "y3",
            "y5",
            "y10",
            "y20",
        ]
        assert frames[-1]["type"] == "done"
        assert frames[-1]["completed_horizons"] == 7
        assert frames[-1]["failed_horizons"] == 0

        # Second identical call hits cache (zero extra snapshot reads!)
        reads_after_first = dict(store.read_counts)
        resp2 = await client.post("/api/v1/strategies/buy-hold-horizons/stream", json=req_body)
        assert resp2.status_code == 200
        frames2 = _parse_ndjson(resp2.text)
        assert frames2[0]["cache_hit"] is True
        assert store.read_counts == reads_after_first

        # Identical included_symbols with different universe/excluded metadata must overlay counts
        subset_body = {
            **req_body,
            "symbols": ["AAPL", "SAN.MC", "TSLA"],
            "excluded_symbols": ["TSLA"],
        }
        resp_overlay = await client.post(
            "/api/v1/strategies/buy-hold-horizons/stream", json=subset_body
        )
        assert resp_overlay.status_code == 200
        frames_overlay = _parse_ndjson(resp_overlay.text)
        assert frames_overlay[0]["cache_hit"] is True
        assert frames_overlay[0]["market_total_assets"] == 3
        assert frames_overlay[0]["excluded_count"] == 1
        assert store.read_counts == reads_after_first
        for hf in [f["horizon"] for f in frames_overlay if f["type"] == "horizon"]:
            assert hf["market_total_assets"] == 3
            expected_excl = (
                1 + len(hf.get("excluded_symbols", [])) + int(hf.get("missing_data_count", 0))
            )
            assert hf["excluded_count"] == expected_excl

        # Partial horizon_ids retry returns only the requested horizon
        retry_body = {**req_body, "horizon_ids": ["y2"]}
        resp3 = await client.post("/api/v1/strategies/buy-hold-horizons/stream", json=retry_body)
        assert resp3.status_code == 200
        frames3 = _parse_ndjson(resp3.text)
        h3 = [f["horizon"] for f in frames3 if f["type"] == "horizon"]
        assert len(h3) == 1
        assert h3[0]["horizon_id"] == "y2"


@pytest.mark.asyncio
async def test_stream_horizons_empty_selection_and_validation() -> None:
    store = _FakeCandleStore({})
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test"),
            candle_store=store,
            ondemand_candle_store=store,
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/strategies/buy-hold-horizons/stream",
            json={
                "strategy_id": "norm200_1s",
                "scope_kind": "market",
                "scope_id": "index:US500",
                "symbols": ["AAPL"],
                "excluded_symbols": ["AAPL"],
            },
        )
        assert resp.status_code == 200
        frames = _parse_ndjson(resp.text)
        assert frames[0]["selection_mode"] == "custom_subset"
        h_frames = [f["horizon"] for f in frames if f["type"] == "horizon"]
        assert len(h_frames) == 7
        assert all(h["status"] == "no_eligible_assets" for h in h_frames)

        # Invalid symbol rejected with 422
        bad = await client.post(
            "/api/v1/strategies/buy-hold-horizons/stream",
            json={
                "scope_id": "bad",
                "symbols": ["../etc/passwd"],
            },
        )
        assert bad.status_code == 422


class _ExplodingCandleStore(NullCandleStore):
    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        raise RuntimeError(f"boom {symbol}")


@pytest.mark.asyncio
async def test_stream_horizons_survives_unexpected_symbol_failure() -> None:
    store = _ExplodingCandleStore()
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test"),
            candle_store=store,
            ondemand_candle_store=store,
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/strategies/buy-hold-horizons/stream",
            json={"scope_id": "wl-boom", "symbols": ["BOOMX"]},
        )
        assert resp.status_code == 200
        frames = _parse_ndjson(resp.text)
        assert frames[-1]["type"] == "done"
        assert frames[-1]["completed_horizons"] == 7
        assert frames[-1]["failed_horizons"] == 0
        h_frames = [f["horizon"] for f in frames if f["type"] == "horizon"]
        assert len(h_frames) == 7
        assert all(h["status"] == "no_eligible_assets" for h in h_frames)
        assert all(h["missing_data_count"] == 1 for h in h_frames)


class _BrokenHorizonStore:
    async def load_cache(self, cache_key: str) -> None:
        raise EOFError("truncated gzip")

    async def save_cache(self, cache_key: str, payload: dict[str, Any], built_at: datetime) -> None:
        raise ValueError("Out of range float values are not JSON compliant")


@pytest.mark.asyncio
async def test_stream_horizons_survives_unexpected_cache_store_failures() -> None:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    wave_candles = [Candle.model_validate(c) for c in fixture["cases"][0]["candles"]]
    store = _FakeCandleStore({"AAPL": _make_snapshot("AAPL", "USD", wave_candles)})
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test"),
            candle_store=store,
            ondemand_candle_store=store,
            horizon_store=_BrokenHorizonStore(),
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/strategies/buy-hold-horizons/stream",
            json={"scope_id": "wl-broken-cache", "symbols": ["AAPL"]},
        )
        assert resp.status_code == 200
        frames = _parse_ndjson(resp.text)
        assert frames[0]["type"] == "meta"
        assert frames[0]["cache_hit"] is False
        assert frames[-1]["type"] == "done"
        assert frames[-1]["completed_horizons"] == 7
        assert frames[-1]["failed_horizons"] == 0


@pytest.mark.asyncio
async def test_horizon_service_pools_start_year_metrics_and_rejects_v1_cache(
    tmp_path: Path,
) -> None:
    from app.models import BuyHoldHorizonsStreamRequest
    from app.services.horizon_service import HorizonService
    from app.services.market_service import MarketService

    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    wave_candles = [Candle.model_validate(c) for c in fixture["cases"][0]["candles"]]
    crash_candles = [Candle.model_validate(c) for c in fixture["cases"][2]["candles"]]
    store = _FakeCandleStore(
        {
            "AAPL": _make_snapshot("AAPL", "USD", wave_candles),
            "MSFT": _make_snapshot("MSFT", "USD", crash_candles),
        }
    )
    h_store = LocalFileHorizonStore(base_dir=tmp_path, prefix="test")
    market_svc = MarketService(
        providers={},
        candle_store=store,
        ondemand_candle_store=store,
    )
    fixed_now = datetime(2024, 6, 15, 12, 0, tzinfo=UTC)
    svc = HorizonService(
        market_service=market_svc,
        horizon_store=h_store,
        utc_clock=lambda: fixed_now,
    )

    req = BuyHoldHorizonsStreamRequest(
        strategy_id="norm200_1s",
        scope_kind="watchlist",
        scope_id="wl-sy",
        symbols=["AAPL", "MSFT"],
    )
    chunks = [chunk async for chunk in svc.stream_horizons(req)]
    frames = _parse_ndjson(b"".join(chunks).decode("utf-8"))
    by_id = {f["horizon"]["horizon_id"]: f["horizon"] for f in frames if f["type"] == "horizon"}

    # With ref_date 2024-06-14:
    # y2 -> 2022-01-01 (pooled across both AAPL and MSFT)
    y2 = by_id["y2"]
    assert y2["status"] == "ready"
    assert y2["start_year_end_date"] is not None
    assert y2["start_year_end_date"].startswith("2022")
    assert y2["start_year_entries_count"] > 0
    assert y2["start_year_capital_deployed"] > 0.0
    assert y2["start_year_return_pct"] == pytest.approx(
        (y2["start_year_bh_profit"] / y2["start_year_capital_deployed"]) * 100.0,
        abs=1e-4,
    )

    # Second identical call hits cache and preserves all 7 start_year_* fields
    chunks_cached = [chunk async for chunk in svc.stream_horizons(req)]
    frames_cached = _parse_ndjson(b"".join(chunks_cached).decode("utf-8"))
    assert frames_cached[0]["cache_hit"] is True
    cached_y2 = next(
        f["horizon"]
        for f in frames_cached
        if f["type"] == "horizon" and f["horizon"]["horizon_id"] == "y2"
    )
    for field in (
        "start_year_end_date",
        "start_year_entries_count",
        "start_year_capital_deployed",
        "start_year_entry_fees",
        "start_year_current_value",
        "start_year_bh_profit",
        "start_year_return_pct",
    ):
        assert cached_y2[field] == y2[field]

    # Directly verify _finalize_horizon guards 0-entry start year on a ready horizon
    from app.models import BuyHoldHorizonDescriptor
    from app.services.horizon_service import _HorizonAccumulator

    acc_zero_sy = _HorizonAccumulator(
        descriptor=BuyHoldHorizonDescriptor(
            horizon_id="y2",
            horizon_label="Y-2",
            requested_start_date="2022-01-01",
        ),
        eligible_count=1,
        entries_count=2,
        capital_deployed=200.0,
        current_value=260.0,
        bh_profit=60.0,
        start_year_end_date="2022-12-30",
        start_year_entries_count=0,
        start_year_capital_deployed=0.0,
        start_year_bh_profit=0.0,
        effective_start_date="2022-01-03",
        end_date="2024-06-14",
        first_entry_date="2023-02-14",
        cashflows_by_date={"2023-02-14": -100.0, "2023-06-01": -100.0, "2024-06-14": 260.0},
    )
    finalized_zero_sy = svc._finalize_horizon(
        acc_zero_sy, market_total_assets=1, user_excluded_count=0
    )
    assert finalized_zero_sy.status == "ready"
    assert finalized_zero_sy.entries_count == 2
    assert finalized_zero_sy.start_year_entries_count == 0
    assert finalized_zero_sy.start_year_bh_profit == 0.0
    assert finalized_zero_sy.start_year_return_pct is None
    assert finalized_zero_sy.start_year_end_date == "2022-12-30"

    # Inject stale schema_version=1 blob under current key and confirm
    # _load_persistent_cache rejects it.
    cache_key = svc._build_cache_key(req, ["AAPL", "MSFT"], "2024-06-14")
    await h_store.save_cache(
        cache_key,
        {
            "schema_version": 1,
            "reference_end_date": "2024-06-14",
            "currency_code": "USD",
            "is_multi_currency": False,
            "distinct_currencies": ["USD"],
            "results_by_id": {},
        },
        fixed_now,
    )
    assert await svc._load_persistent_cache(cache_key, fixed_now) is None


@pytest.mark.asyncio
async def test_stream_horizons_dca_weekly_and_recent_entries_rejected(tmp_path: Path) -> None:
    from app.models import BuyHoldHorizonsStreamRequest
    from app.services.horizon_service import HorizonService
    from app.services.market_service import MarketService

    dca_fixture = json.loads(
        (Path(__file__).parent / "fixtures" / "dca_weekly_golden.json").read_text(encoding="utf-8")
    )
    eq_case = dca_fixture["cases"][0]
    eq_candles = [Candle.model_validate(c) for c in eq_case["candles"]]
    store = _FakeCandleStore({"SPY": _make_snapshot("SPY", "USD", eq_candles)})
    h_store = LocalFileHorizonStore(base_dir=tmp_path, prefix="test")

    # 1. Verify HorizonService dispatches dca_weekly and produces exact golden horizon metrics
    fixed_now = datetime.fromtimestamp(eq_case["now_epoch_seconds"], tz=UTC)
    market_svc = MarketService(
        providers={},
        candle_store=store,
        ondemand_candle_store=store,
    )
    horizon_svc = HorizonService(
        market_service=market_svc,
        horizon_store=h_store,
        utc_clock=lambda: fixed_now,
    )
    req = BuyHoldHorizonsStreamRequest(
        strategy_id="dca_weekly",
        scope_kind="watchlist",
        scope_id="wl-dca",
        symbols=["SPY"],
        excluded_symbols=[],
        params={"allocation": 50.0, "fee_pct": 0.0},  # type: ignore[arg-type]
        horizon_ids=["ytd"],
    )
    svc_frames = [
        json.loads(chunk.decode("utf-8")) async for chunk in horizon_svc.stream_horizons(req)
    ]
    assert svc_frames[0]["type"] == "meta"
    assert svc_frames[0]["strategy_id"] == "dca_weekly"
    assert svc_frames[0]["buy_per_trade"] == 50.0
    horizon_frames = [f["horizon"] for f in svc_frames if f["type"] == "horizon"]
    assert len(horizon_frames) == 1
    ytd = horizon_frames[0]
    assert ytd["horizon_id"] == "ytd"
    assert ytd["status"] == "ready"
    assert ytd["entries_count"] == 3
    assert ytd["capital_deployed"] == pytest.approx(150.0, abs=1e-9)
    assert ytd["entry_fees"] == pytest.approx(0.0, abs=1e-9)
    assert ytd["current_value"] == pytest.approx(140.0, abs=1e-9)
    assert ytd["bh_profit"] == pytest.approx(-10.0, abs=1e-9)
    assert ytd["end_date"] == "2025-04-25"
    assert svc_frames[-1]["type"] == "done"

    # 2. Verify HTTP endpoint accepts dca_weekly and recent-entries endpoints reject it
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test"),
            candle_store=store,
            ondemand_candle_store=store,
            horizon_store=h_store,
        )
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/strategies/buy-hold-horizons/stream",
            json={
                "strategy_id": "dca_weekly",
                "scope_kind": "watchlist",
                "scope_id": "wl-dca",
                "symbols": ["SPY"],
                "excluded_symbols": [],
                "params": {"allocation": 50.0, "fee_pct": 0.0},
                "horizon_ids": ["ytd"],
            },
        )
        assert resp.status_code == 200
        frames = _parse_ndjson(resp.text)
        assert frames[0]["type"] == "meta"
        assert frames[0]["strategy_id"] == "dca_weekly"
        assert frames[0]["buy_per_trade"] == 50.0
        assert frames[-1]["type"] == "done"

        # Recent Entries POST & GET must reject dca_weekly
        re_post = await client.post(
            "/api/v1/strategies/recent-entries/stream",
            json={"strategy_ids": ["dca_weekly"]},
        )
        assert re_post.status_code == 422
        re_get = await client.get(
            "/api/v1/strategies/recent-entries",
            params={"strategy_ids": "dca_weekly"},
        )
        assert re_get.status_code == 422
