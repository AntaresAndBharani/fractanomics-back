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
    app = create_app(
        settings=Settings(app_env="test"),
        candle_store=store,
        ondemand_candle_store=store,
        horizon_store=h_store,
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
    app = create_app(
        settings=Settings(app_env="test"),
        candle_store=store,
        ondemand_candle_store=store,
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
    app = create_app(
        settings=Settings(app_env="test"),
        candle_store=store,
        ondemand_candle_store=store,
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
    app = create_app(
        settings=Settings(app_env="test"),
        candle_store=store,
        ondemand_candle_store=store,
        horizon_store=_BrokenHorizonStore(),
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
