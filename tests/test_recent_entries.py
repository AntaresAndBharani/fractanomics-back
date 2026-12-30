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
from tests.auth_helpers import authenticate_test_app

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
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test", recent_entries_refresh_cooldown_seconds=3600),
            candle_store=store,
            ondemand_candle_store=store,
            recent_entries_store=re_store,
        )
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
        assert [s["strategy_id"] for s in p1["strategies"]] == ["norm200_1s", "ha_ma_1m"]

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
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test"),
            candle_store=store,
            ondemand_candle_store=store,
            recent_entries_store=re_store,
        )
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
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test"),
            candle_store=store,
            ondemand_candle_store=store,
            recent_entries_store=LocalFileHorizonStore(base_dir=tmp_path, prefix="t", folder="r"),
        )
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


def test_decode_gzip_tail_json_variants_and_errors() -> None:
    import gzip

    from app.storage.candle_store import (
        CandleStoreError,
        FastCandle,
        _decode_gzip_tail_json,
        _encode_gzip_json,
    )

    candles, _, _ = _case(0)
    snap = _snapshot("US500", candles)
    gz = _encode_gzip_json(snap)

    # Larger than max_tail_bytes: returns normalized currency and a non-empty tail subset
    ccy, tail = _decode_gzip_tail_json(gz, max_tail_bytes=2_000)
    assert ccy == "USD"
    assert 0 < len(tail) < len(candles)
    assert isinstance(tail[-1], FastCandle)
    assert tail[-1].time == candles[-1].time
    assert tail[-1].close == candles[-1].close

    # Smaller than max_tail_bytes: returns all candles
    ccy_all, all_fast = _decode_gzip_tail_json(gz, max_tail_bytes=10_000_000)
    assert ccy_all == "USD"
    assert len(all_fast) == len(candles)

    # Empty candles array
    empty_snap = _snapshot("US500", [])
    ccy_empty, empty_list = _decode_gzip_tail_json(_encode_gzip_json(empty_snap))
    assert ccy_empty == "USD"
    assert empty_list == []

    # Pretty-printed non-compact JSON fallback (and non-gzipped bytes)
    pretty = json.dumps(snap.model_dump(mode="json"), indent=2).encode("utf-8")
    ccy_p, fast_p = _decode_gzip_tail_json(pretty)
    assert ccy_p == "USD"
    assert len(fast_p) == len(candles)

    # Trailing-candles object layout (no fields after candles)
    trailing = json.dumps(
        {
            "currency": "eur",
            "candles": [c.model_dump(mode="json") for c in candles[:5]],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    ccy_t, fast_t = _decode_gzip_tail_json(gzip.compress(trailing))
    assert ccy_t == "EUR"
    assert len(fast_t) == 5

    # Corrupt JSON raises CandleStoreError
    with pytest.raises(CandleStoreError):
        _decode_gzip_tail_json(b"{not-valid-json")

    # Corrupt gzip raises CandleStoreError
    with pytest.raises(CandleStoreError):
        _decode_gzip_tail_json(b"\x1f\x8b\x00\x00bad")

    # Valid gzip header with a corrupt deflate body raises CandleStoreError (not zlib.error)
    with pytest.raises(CandleStoreError):
        _decode_gzip_tail_json(gz[:20] + b"\xff" * 50)


def test_fast_candle_extractor_parity_with_pydantic_candle() -> None:
    from app.storage.candle_store import _decode_gzip_tail_json, _encode_gzip_json

    candles, tc, now_epoch = _case(0)
    params = _params(tc)
    _, fast_candles = _decode_gzip_tail_json(
        _encode_gzip_json(_snapshot("US500", candles)),
        max_tail_bytes=10_000_000,
    )
    ref = extract_recent_entries_norm200(
        candles,
        params,
        as_of_date="2100-01-01",
        lookback_days=10**6,
        now_epoch_seconds=now_epoch,
    )
    got = extract_recent_entries_norm200(
        fast_candles,
        params,
        as_of_date="2100-01-01",
        lookback_days=10**6,
        now_epoch_seconds=now_epoch,
    )
    assert got == ref


@pytest.mark.asyncio
async def test_local_and_gcs_load_daily_tail_and_market_service_fallback(
    tmp_path: Path,
) -> None:
    from app.services.market_service import MarketService
    from app.storage.candle_store import (
        GcsCandleStore,
        LocalFileCandleStore,
        _encode_gzip_json,
    )

    candles, _, _ = _case(0)
    snap = _snapshot("US500", candles)
    local_store = LocalFileCandleStore(base_dir=tmp_path, prefix="t")
    await local_store.save_daily(snap)
    loaded = await local_store.load_daily_tail("US500", max_tail_bytes=10_000_000)
    assert loaded is not None
    assert loaded[0] == "USD"
    assert len(loaded[1]) == len(candles)
    assert await local_store.load_daily_tail("MISSING") is None

    # GCS store: 200 gzipped, 404 -> None, 401 -> token refresh retry
    gz_bytes = _encode_gzip_json(snap)
    calls = {"token": 0, "get": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if "metadata" in str(request.url):
            calls["token"] += 1
            return httpx.Response(
                200, json={"access_token": f"tok-{calls['token']}", "expires_in": 3600}
            )
        calls["get"] += 1
        if "MISSING" in str(request.url):
            return httpx.Response(404, json={"error": {"message": "No such object"}})
        if calls["get"] == 1:
            return httpx.Response(401, text="unauthorized")
        return httpx.Response(200, content=gz_bytes)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        gcs = GcsCandleStore(client=client, bucket="bkt", prefix="cert")
        res = await gcs.load_daily_tail("US500", max_tail_bytes=10_000_000)
        assert res is not None and res[0] == "USD" and len(res[1]) == len(candles)
        assert calls["token"] == 2
        assert await gcs.load_daily_tail("MISSING") is None

    # MarketService.load_daily_tail_for_strategy works with tail-capable store
    svc_fast = MarketService(
        providers={},
        candle_store=local_store,
        ondemand_candle_store=local_store,
    )
    ccy_fast, bars_fast = await svc_fast.load_daily_tail_for_strategy("US500")
    assert ccy_fast == "USD"
    assert bars_fast is not None and len(bars_fast) == len(candles)

    # MarketService.load_daily_tail_for_strategy falls back cleanly to load_daily-only store
    fake_store = _FakeCandleStore({"US500": snap})
    svc_fallback = MarketService(
        providers={},
        candle_store=fake_store,
        ondemand_candle_store=fake_store,
    )
    ccy_fb, bars_fb = await svc_fallback.load_daily_tail_for_strategy("US500")
    assert ccy_fb == "USD"
    assert bars_fb is not None and len(bars_fb) == len(candles)


@pytest.mark.asyncio
async def test_tail_loader_resolves_missing_snapshot_currency_from_instrument_spec(
    tmp_path: Path,
) -> None:
    from app.services.market_service import MarketService
    from app.storage.candle_store import (
        LocalFileCandleStore,
        _decode_gzip_tail_json,
        _encode_gzip_json,
    )

    candles, _, _ = _case(0)
    # Curated sync snapshots do not carry ``currency``; the instrument spec must supply it.
    snap = _snapshot("DAX40", candles).model_copy(update={"currency": None})
    ccy_raw, _ = _decode_gzip_tail_json(_encode_gzip_json(snap))
    assert ccy_raw is None

    store = LocalFileCandleStore(base_dir=tmp_path, prefix="t")
    await store.save_daily(snap)
    svc = MarketService(providers={}, candle_store=store, ondemand_candle_store=store)
    ccy, bars = await svc.load_daily_tail_for_strategy("DAX40")
    assert ccy == "EUR"
    assert bars is not None and len(bars) > 0

    # Parity with the full-snapshot loader used before the tail fast path.
    ccy_full, _ = await svc.load_daily_snapshot_for_strategy("DAX40")
    assert ccy_full == ccy


@pytest.mark.asyncio
async def test_get_recent_entries_snapshot_etag_refresh_fallback_and_extras(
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
    app_unauth = create_app(
        settings=Settings(app_env="test"),
        candle_store=store,
        ondemand_candle_store=store,
        recent_entries_store=re_store,
    )
    transport_unauth = httpx.ASGITransport(app=app_unauth)
    async with httpx.AsyncClient(transport=transport_unauth, base_url="http://test") as client:
        unauth = await client.get("/api/v1/strategies/recent-entries")
        assert unauth.status_code == 401

    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test", recent_entries_latest_ram_ttl_seconds=300),
            candle_store=store,
            ondemand_candle_store=store,
            recent_entries_store=re_store,
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Missing snapshot returns 404 RECENT_ENTRIES_SNAPSHOT_MISSING
        missing = await client.get("/api/v1/strategies/recent-entries")
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "RECENT_ENTRIES_SNAPSHOT_MISSING"
        assert missing.headers["cache-control"] == "no-store"

        # Invalid query params return 422
        bad = await client.get("/api/v1/strategies/recent-entries?strategy_ids=bogus")
        assert bad.status_code == 422

        # Stream fallback warms both dated and latest keys
        r_stream = await client.post("/api/v1/strategies/recent-entries/stream", json={})
        assert r_stream.status_code == 200
        stream_payload = _ndjson(r_stream.text)[-2]["payload"]

        # GET now returns 200 immediately with ETag and caching headers
        r1 = await client.get("/api/v1/strategies/recent-entries")
        assert r1.status_code == 200
        assert r1.headers["cache-control"] == "private, max-age=300"
        assert "etag" in r1.headers
        assert "x-snapshot-built-at" in r1.headers
        etag = r1.headers["etag"]
        p1 = r1.json()
        assert p1["cached"] is True
        assert p1["entries"] == stream_payload["entries"]

        # Matching If-None-Match returns 304
        r304 = await client.get(
            "/api/v1/strategies/recent-entries",
            headers={"If-None-Match": etag},
        )
        assert r304.status_code == 304

        # refresh=true bypasses RAM cache and sets Cache-Control: no-store
        r_refresh = await client.get(
            "/api/v1/strategies/recent-entries?refresh=true",
            headers={"If-None-Match": etag},
        )
        assert r_refresh.status_code == 200
        assert r_refresh.headers["cache-control"] == "no-store"

        # extra_symbols are scanned and merged without altering curated base
        r_extra = await client.get(
            "/api/v1/strategies/recent-entries?extra_symbols=ZZEXTRA,zzextra"
        )
        assert r_extra.status_code == 200
        p_extra = r_extra.json()
        assert p_extra["scanned_count"] == 3
        assert p_extra["total_universe_count"] == 4
        assert r_extra.headers["etag"] != etag


@pytest.mark.asyncio
async def test_get_snapshot_serves_prior_day_and_rejects_expired_and_dated_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.market_service import MarketService

    candles, _ = _shifted_candles()
    universe = ALL_CURATED_INSTRUMENTS[:2]
    monkeypatch.setattr(svc_module, "ALL_CURATED_INSTRUMENTS", universe)
    store = _FakeCandleStore({s.symbol: _snapshot(s.symbol, candles) for s in universe})
    re_store = LocalFileHorizonStore(
        base_dir=tmp_path, prefix="test", folder="candles-ondemand/recent-entries/1D"
    )
    day1 = datetime(2026, 12, 20, 2, 10, tzinfo=UTC)
    svc_day1 = svc_module.RecentEntriesService(
        market_service=MarketService(providers={}, candle_store=store, ondemand_candle_store=store),
        store=re_store,
        max_snapshot_age_days=7,
        utc_clock=lambda: day1,
    )
    res = await svc_day1.precompute_curated_entries()
    assert res.scanned_count == 2
    assert res.total_universe_count == 2

    # 3 days later: prior-day latest snapshot is served immediately
    day4 = day1 + timedelta(days=3)
    svc_day4 = svc_module.RecentEntriesService(
        market_service=MarketService(providers={}, candle_store=store, ondemand_candle_store=store),
        store=re_store,
        max_snapshot_age_days=7,
        utc_clock=lambda: day4,
    )
    snap = await svc_day4.get_snapshot()
    assert snap is not None
    assert snap.payload["as_of_date"] == res.as_of_date
    assert snap.payload["cached"] is True

    # 8 days later: exceeds max_snapshot_age_days -> returns None
    day9 = day1 + timedelta(days=8)
    svc_day9 = svc_module.RecentEntriesService(
        market_service=MarketService(providers={}, candle_store=store, ondemand_candle_store=store),
        store=re_store,
        max_snapshot_age_days=7,
        utc_clock=lambda: day9,
    )
    assert await svc_day9.get_snapshot() is None

    # Backward-compat: dated key alone (latest deleted) is still served
    latest_key = svc_module.RecentEntriesService._latest_cache_key(STRATEGY_IDS)
    for path in tmp_path.rglob(f"{latest_key}.json.gz"):
        path.unlink()
    assert await svc_day1.get_snapshot() is not None


@pytest.mark.asyncio
async def test_precompute_cli_happy_path_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import precompute_entries as cli_module
    from app.storage.candle_store import LocalFileCandleStore

    candles, _ = _shifted_candles()
    universe = ALL_CURATED_INSTRUMENTS[:2]
    monkeypatch.setattr(svc_module, "ALL_CURATED_INSTRUMENTS", universe)

    # Fails without configured persistent store
    with pytest.raises(RuntimeError, match="No persistent 1D candle store"):
        await cli_module.precompute_entries(settings=Settings(app_env="test"))

    local_store = LocalFileCandleStore(base_dir=tmp_path, prefix="test")
    await local_store.save_daily(_snapshot(universe[0].symbol, candles))

    # Fails when coverage < 50% (1/2 would be exactly 50%, so use 3 symbols with 1 stored)
    universe3 = ALL_CURATED_INSTRUMENTS[:3]
    monkeypatch.setattr(svc_module, "ALL_CURATED_INSTRUMENTS", universe3)
    cfg = Settings(app_env="test", history_local_dir=str(tmp_path), history_gcs_prefix="test")
    with pytest.raises(RuntimeError, match="Insufficient valid assets scanned"):
        await cli_module.precompute_entries(settings=cfg)

    # Succeeds with allow_partial=True
    res = await cli_module.precompute_entries(settings=cfg, allow_partial=True)
    assert res.scanned_count == 1
    assert res.missing_data_count == 2
    assert res.total_universe_count == 3


def test_precompute_cli_main_exits_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app import precompute_entries as cli_module
    from app.storage.candle_store import LocalFileCandleStore

    candles, _ = _shifted_candles()
    universe = ALL_CURATED_INSTRUMENTS[:2]
    monkeypatch.setattr(svc_module, "ALL_CURATED_INSTRUMENTS", universe)
    local_store = LocalFileCandleStore(base_dir=tmp_path, prefix="test")
    asyncio.run(local_store.save_daily(_snapshot(universe[0].symbol, candles)))
    asyncio.run(local_store.save_daily(_snapshot(universe[1].symbol, candles)))
    monkeypatch.setenv("HISTORY_LOCAL_DIR", str(tmp_path))
    monkeypatch.setenv("HISTORY_GCS_PREFIX", "test")
    assert cli_module.main([]) == 0
