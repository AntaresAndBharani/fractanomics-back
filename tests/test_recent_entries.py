from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.instruments import ALL_CURATED_INSTRUMENTS
from app.main import create_app
from app.models import Candle, DailyHistorySnapshot, RecentEntriesStreamRequest
from app.services import recent_entries_service as svc_module
from app.services.recent_entries_service import classify_entry_windows
from app.storage.candle_store import NullCandleStore
from app.storage.horizon_store import LocalFileHorizonStore
from app.strategies import (
    Norm200Params,
    extract_recent_entries_norm200,
    prepare_norm200_series,
    simulate_buy_hold_horizon,
)
from app.strategies.norm200 import DAY_SECONDS, iso_date_to_epoch
from app.strategies.registry import STRATEGY_IDS, get_all_strategies, get_strategy

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "norm200_golden.json"
FAR = 100_000


def _fixture() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _case(idx: int) -> tuple[list[Candle], dict[str, Any], int]:
    fx = _fixture()
    tc = fx["cases"][idx]
    return (
        [Candle.model_validate(c) for c in tc["candles"]],
        tc,
        int(fx["now_epoch_seconds"]),
    )


def _params(tc: dict[str, Any]) -> Norm200Params:
    p = tc["params"]
    return Norm200Params(
        allocation=p["allocation"],
        fee_pct=p["fee_pct"],
        sl_pct=p["sl_pct"],
        time_stop_bars=p["time_stop_bars"],
        re_arm_depth=p["re_arm_depth"],
    )


def _plus_days(iso: str, days: int) -> str:
    return (datetime.fromisoformat(iso) + timedelta(days=days)).date().isoformat()


@pytest.mark.parametrize("idx", [0, 1, 2])
def test_extractor_parity_with_full_history_simulation(idx: int) -> None:
    candles, tc, now_epoch = _case(idx)
    params = _params(tc)
    recs = extract_recent_entries_norm200(
        candles,
        params,
        as_of_date="2100-01-01",
        lookback_days=10**6,
        now_epoch_seconds=now_epoch,
    )
    executed = [r for r in recs if r.entry_kind == "executed"]
    prepared = prepare_norm200_series(candles, now_epoch_seconds=now_epoch)
    full = simulate_buy_hold_horizon(
        prepared, params, prepared.isos[0], strict_pre_start_gate=False
    )
    assert len(executed) == full.entry_count
    assert executed[0].entry_date == full.first_entry_date
    # Entries after the golden start date match the golden expectation.
    start = tc["params"]["start_date"]
    after = [r for r in executed if r.entry_date is not None and r.entry_date >= start]
    exp = tc["expected"]
    assert len(after) == exp["entry_count"]
    assert after[0].entry_date == exp["first_entry_date"]


def test_statuses_and_fields_are_consistent_and_finite() -> None:
    for idx in (0, 1, 2):
        candles, tc, now_epoch = _case(idx)
        recs = extract_recent_entries_norm200(
            candles,
            _params(tc),
            as_of_date="2100-01-01",
            lookback_days=10**6,
            now_epoch_seconds=now_epoch,
        )
        assert recs
        for r in recs:
            assert r.trade_status in {
                "signal_pending",
                "open",
                "closed_tp",
                "closed_sl",
                "closed_time_stop",
            }
            for v in (r.current_price, r.z_score, r.norm_value):
                assert math.isfinite(v)
            if r.entry_kind == "executed":
                assert r.entry_price is not None and r.entry_date is not None
                assert r.return_since_entry_pct is not None
                assert math.isfinite(r.return_since_entry_pct)
                if r.trade_status == "open":
                    assert r.exit_date is None and r.exit_price is None
                else:
                    assert r.exit_date is not None and r.exit_price is not None
            else:
                assert r.trade_status == "signal_pending"
                assert r.entry_price is None and r.return_since_entry_pct is None


def test_tight_stop_produces_closed_sl_including_entry_bar() -> None:
    candles, tc, now_epoch = _case(0)
    recs = extract_recent_entries_norm200(
        candles,
        Norm200Params(sl_pct=1.0),
        as_of_date="2100-01-01",
        lookback_days=10**6,
        now_epoch_seconds=now_epoch,
    )
    sl = [r for r in recs if r.trade_status == "closed_sl"]
    assert sl
    assert all(r.return_since_entry_pct is not None and r.return_since_entry_pct < 0 for r in sl)
    assert any(r.exit_date == r.entry_date for r in sl) or all(
        r.exit_date is not None and r.entry_date is not None and r.exit_date >= r.entry_date
        for r in sl
    )


def test_lookback_window_boundaries() -> None:
    candles, tc, now_epoch = _case(0)
    params = _params(tc)
    recs = extract_recent_entries_norm200(
        candles, params, as_of_date="2100-01-01", lookback_days=10**6, now_epoch_seconds=now_epoch
    )
    entry = next(r for r in recs if r.entry_kind == "executed" and r.entry_date)
    e = entry.entry_date
    assert e is not None
    for k, expect in [(-1, False), (0, True), (3, True), (7, True), (14, True), (15, False)]:
        out = extract_recent_entries_norm200(
            candles,
            params,
            as_of_date=_plus_days(e, k),
            lookback_days=14,
            now_epoch_seconds=now_epoch,
        )
        hit = [r for r in out if r.entry_date == e]
        assert bool(hit) is expect, k
        if hit:
            assert hit[0].age_calendar_days == k


def test_pending_signal_and_staleness_cutoff() -> None:
    candles, tc, now_epoch = _case(0)
    params = _params(tc)
    recs = extract_recent_entries_norm200(
        candles, params, as_of_date="2100-01-01", lookback_days=10**6, now_epoch_seconds=now_epoch
    )
    ex = next(r for r in recs if r.entry_kind == "executed")
    sig_date = ex.signal_date
    cutoff = iso_date_to_epoch(sig_date) + DAY_SECONDS
    trunc = [c for c in candles if c.time < cutoff]
    now = cutoff + DAY_SECONDS // 2
    for k, expect in [(0, True), (5, True), (6, False)]:
        out = extract_recent_entries_norm200(
            trunc,
            params,
            as_of_date=_plus_days(sig_date, k),
            now_epoch_seconds=now,
        )
        sig = [r for r in out if r.entry_kind == "signal"]
        assert bool(sig) is expect, k
        if sig:
            assert sig[0].trade_status == "signal_pending"
            assert sig[0].signal_date == sig_date
            assert sig[0].last_closed_date == sig_date
    assert extract_recent_entries_norm200(candles[:10], params, now_epoch_seconds=now) == []


def test_classify_entry_windows() -> None:
    assert classify_entry_windows("signal", 0) == ["today", "3d", "1w", "2w"]
    assert classify_entry_windows("executed", 0) == ["today", "3d", "1w", "2w"]
    assert classify_entry_windows("executed", 1) == ["3d", "1w", "2w"]
    assert classify_entry_windows("executed", 3) == ["3d", "1w", "2w"]
    assert classify_entry_windows("executed", 4) == ["1w", "2w"]
    assert classify_entry_windows("executed", 7) == ["1w", "2w"]
    assert classify_entry_windows("executed", 8) == ["2w"]
    assert classify_entry_windows("executed", 14) == ["2w"]
    assert classify_entry_windows("executed", 15) == []


def test_registry_and_request_validation() -> None:
    assert "norm200_1s" in STRATEGY_IDS
    desc = get_strategy("norm200_1s")
    assert desc is not None and desc.short_name == "Norm200 1σ"
    assert get_strategy("nope") is None
    assert [d.strategy_id for d in get_all_strategies()] == list(STRATEGY_IDS)
    with pytest.raises(ValueError):
        RecentEntriesStreamRequest(strategy_ids=["bogus"])
    with pytest.raises(ValueError):
        RecentEntriesStreamRequest(extra="x")  # type: ignore[call-arg]
    req = RecentEntriesStreamRequest(extra_symbols=[" aapl ", "AAPL", "msft"])
    assert req.extra_symbols == ["AAPL", "MSFT"]


class _FakeCandleStore(NullCandleStore):
    def __init__(self, snapshots: dict[str, DailyHistorySnapshot]) -> None:
        self._snapshots = snapshots

    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        return self._snapshots.get(symbol)


def _snapshot(symbol: str, candles: list[Candle]) -> DailyHistorySnapshot:
    return DailyHistorySnapshot(
        symbol=symbol,
        provider="yahoo",
        upstream_symbol=symbol,
        synced_at=datetime(2026, 12, 22, 1, 0, tzinfo=UTC),
        candles=candles,
        currency="USD",
    )


def _ndjson(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _shifted_candles() -> tuple[list[Candle], str]:
    """Golden wave candles shifted so the final bar is yesterday (UTC)."""
    candles, _, _ = _case(0)
    last_day = candles[-1].time // DAY_SECONDS
    yesterday = (datetime.now(UTC) - timedelta(days=1)).date()
    target_day = (
        int(datetime(yesterday.year, yesterday.month, yesterday.day, tzinfo=UTC).timestamp())
        // DAY_SECONDS
    )
    shift = (target_day - last_day) * DAY_SECONDS
    shifted = [c.model_copy(update={"time": c.time + shift}) for c in candles]
    return shifted, yesterday.isoformat()


@pytest.mark.asyncio
async def test_stream_frames_cache_refresh_extras_and_degraded_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candles, _ = _shifted_candles()
    universe = ALL_CURATED_INSTRUMENTS[:3]
    monkeypatch.setattr(svc_module, "ALL_CURATED_INSTRUMENTS", universe)
    snaps = {s.symbol: _snapshot(s.symbol, candles) for s in universe[:2]}
    snaps["ZZEXTRA"] = _snapshot("ZZEXTRA", candles)
    store = _FakeCandleStore(snaps)
    re_store = LocalFileHorizonStore(
        base_dir=tmp_path, prefix="test", folder="candles-ondemand/recent-entries/1D"
    )
    app = create_app(
        settings=Settings(app_env="test", recent_entries_refresh_cooldown_seconds=3600),
        candle_store=store,
        ondemand_candle_store=store,
        recent_entries_store=re_store,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        bad = await client.post(
            "/api/v1/strategies/recent-entries/stream", json={"strategy_ids": ["bogus"]}
        )
        assert bad.status_code == 422

        r1 = await client.post("/api/v1/strategies/recent-entries/stream", json={})
        assert r1.status_code == 200
        assert r1.headers["content-type"].startswith("application/x-ndjson")
        assert r1.headers["cache-control"] == "no-store"
        assert "content-encoding" not in r1.headers
        f1 = _ndjson(r1.text)
        types = [f["type"] for f in f1]
        assert types[0] == "meta" and types[-2:] == ["result", "done"]
        assert "progress" in types
        p1 = f1[-2]["payload"]
        # 2 of 3 symbols scanned (>= 50%) -> cached
        assert p1["scanned_count"] == 2 and p1["missing_data_count"] == 1
        assert p1["total_universe_count"] == 3
        assert p1["cached"] is False and f1[-1]["cached"] is False
        assert p1["counts"]["total_entries"] == len(p1["entries"])
        assert [s["strategy_id"] for s in p1["strategies"]] == ["norm200_1s"]

        r2 = await client.post("/api/v1/strategies/recent-entries/stream", json={})
        f2 = _ndjson(r2.text)
        assert f2[-1]["cached"] is True and f2[-2]["payload"]["cached"] is True
        assert [t["type"] for t in f2] == ["meta", "result", "done"]
        assert f2[-2]["payload"]["entries"] == p1["entries"]

        # first refresh rebuilds; a second one inside the cooldown is served from cache
        r3 = await client.post("/api/v1/strategies/recent-entries/stream", json={"refresh": True})
        assert _ndjson(r3.text)[-1]["cached"] is False
        r3b = await client.post("/api/v1/strategies/recent-entries/stream", json={"refresh": True})
        assert _ndjson(r3b.text)[-1]["cached"] is True

        # extra_symbols are scanned on the fly and merged
        r4 = await client.post(
            "/api/v1/strategies/recent-entries/stream", json={"extra_symbols": ["ZZEXTRA"]}
        )
        p4 = _ndjson(r4.text)[-2]["payload"]
        assert p4["scanned_count"] == 3
        assert p4["total_universe_count"] == 4
        extra_rows = [e for e in p4["entries"] if e["symbol"] == "ZZEXTRA"]
        assert all(e["curated"] is False for e in extra_rows)
        assert p4["counts"]["total_entries"] == len(p4["entries"])
        assert len(p4["entries"]) == len(p1["entries"]) + len(extra_rows)


@pytest.mark.asyncio
async def test_degraded_build_is_not_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    candles, _ = _shifted_candles()
    universe = ALL_CURATED_INSTRUMENTS[:4]
    monkeypatch.setattr(svc_module, "ALL_CURATED_INSTRUMENTS", universe)
    store = _FakeCandleStore({universe[0].symbol: _snapshot(universe[0].symbol, candles)})
    re_store = LocalFileHorizonStore(base_dir=tmp_path, prefix="test", folder="rec")
    app = create_app(
        settings=Settings(app_env="test"),
        candle_store=store,
        ondemand_candle_store=store,
        recent_entries_store=re_store,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(2):
            r = await client.post("/api/v1/strategies/recent-entries/stream", json={})
            frames = _ndjson(r.text)
            assert frames[-1]["cached"] is False
            assert frames[-2]["payload"]["scanned_count"] == 1
    assert not list(tmp_path.rglob("*.json*"))


@pytest.mark.asyncio
async def test_stale_symbol_is_judged_against_as_of_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symbol whose last bar is old must not surface signals/entries as 'today'."""
    candles, yesterday = _shifted_candles()
    stale = [c.model_copy(update={"time": c.time - 40 * DAY_SECONDS}) for c in candles]
    universe = ALL_CURATED_INSTRUMENTS[:2]
    monkeypatch.setattr(svc_module, "ALL_CURATED_INSTRUMENTS", universe)
    store = _FakeCandleStore(
        {
            universe[0].symbol: _snapshot(universe[0].symbol, candles),
            universe[1].symbol: _snapshot(universe[1].symbol, stale),
        }
    )
    app = create_app(
        settings=Settings(app_env="test"),
        candle_store=store,
        ondemand_candle_store=store,
        recent_entries_store=LocalFileHorizonStore(base_dir=tmp_path, prefix="t", folder="r"),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post("/api/v1/strategies/recent-entries/stream", json={})
    payload = _ndjson(r.text)[-2]["payload"]
    assert payload["as_of_date"] == yesterday
    stale_rows = [e for e in payload["entries"] if e["symbol"] == universe[1].symbol]
    assert stale_rows == []
    for e in payload["entries"]:
        assert 0 <= e["age_calendar_days"] <= 14


def test_extractor_age_is_relative_to_as_of_date_not_last_bar() -> None:
    candles, tc, now_epoch = _case(0)
    params = _params(tc)
    recs = extract_recent_entries_norm200(
        candles, params, as_of_date="2100-01-01", lookback_days=10**6, now_epoch_seconds=now_epoch
    )
    e = next(r.entry_date for r in recs if r.entry_kind == "executed" and r.entry_date)
    assert e is not None
    out = extract_recent_entries_norm200(
        candles, params, as_of_date=_plus_days(e, 2), now_epoch_seconds=now_epoch
    )
    hit = [r for r in out if r.entry_date == e]
    assert hit and hit[0].age_calendar_days == 2
