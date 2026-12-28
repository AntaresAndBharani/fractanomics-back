from __future__ import annotations

import asyncio
import gzip
import json
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.instruments import resolve_bundle_scope
from app.main import create_app
from app.models import (
    CURRENT_SCHEMA_VERSION,
    Candle,
    DailyHistorySnapshot,
    encode_compact_candle,
)
from app.services.market_service import MarketService, is_bundle_fresh
from app.storage.bundle_store import BundleBlob
from tests.auth_helpers import authenticate_test_app


class _FakeCandleStore:
    def __init__(self, snapshots: dict[str, DailyHistorySnapshot], delay_s: float = 0.0) -> None:
        self._snapshots = snapshots
        self._delay_s = delay_s
        self.load_calls: list[str] = []

    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        self.load_calls.append(symbol)
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        return self._snapshots.get(symbol.upper())

    async def save_daily(self, snapshot: DailyHistorySnapshot) -> None:
        self._snapshots[snapshot.symbol.upper()] = snapshot


class _FakeBundleStore:
    def __init__(self, initial: dict[str, BundleBlob] | None = None) -> None:
        self.blobs: dict[str, BundleBlob] = dict(initial or {})
        self.save_calls = 0

    async def load_bundle(self, scope: str) -> BundleBlob | None:
        return self.blobs.get(scope)

    async def save_bundle(self, scope: str, payload_gz: bytes, built_at: datetime) -> BundleBlob:
        self.save_calls += 1
        blob = BundleBlob(
            payload_gz=payload_gz,
            etag=f'"v{self.save_calls}"',
            updated_at=built_at.astimezone(UTC),
        )
        self.blobs[scope] = blob
        return blob


def _make_snapshot(symbol: str, *, flags: list[str] | None = None) -> DailyHistorySnapshot:
    now = datetime(2026, 12, 22, 1, 0, 0, tzinfo=UTC)
    return DailyHistorySnapshot(
        schema_version=CURRENT_SCHEMA_VERSION,
        symbol=symbol,
        provider="yahoo",
        upstream_symbol=symbol,
        synced_at=now,
        candles=[
            Candle(
                time=1_700_000_000,
                open=10.0,
                high=12.0,
                low=9.5,
                close=11.5,
                volume=1000.0,
                flags=flags or [],  # type: ignore[arg-type]
            ),
            Candle(
                time=1_700_086_400,
                open=11.5,
                high=13.0,
                low=11.0,
                close=12.25,
                volume=1200.0,
            ),
        ],
    )


def test_resolve_bundle_scope() -> None:
    scope, specs = resolve_bundle_scope("index:ibex35")
    assert scope == "index:IBEX35"
    assert len(specs) >= 30

    tab_scope, tab_specs = resolve_bundle_scope("tab:CRYPTO")
    assert tab_scope == "tab:crypto"
    assert len(tab_specs) >= 15

    alias_scope, alias_specs = resolve_bundle_scope("group:indices")
    assert alias_scope == "tab:indices"
    assert len(alias_specs) >= 20

    for bad in ("index:UNKNOWN", "tab:stocks", "invalid", "index:", "foo:bar"):
        with pytest.raises(ValueError):
            resolve_bundle_scope(bad)


def test_is_bundle_fresh_utc_window() -> None:
    # After 02:00 UTC: must be built at/after today's 02:00 UTC cutoff.
    now_after = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
    assert is_bundle_fresh(datetime(2026, 12, 22, 2, 0, 0, tzinfo=UTC), now_after) is True
    assert is_bundle_fresh(datetime(2026, 12, 22, 1, 59, 59, tzinfo=UTC), now_after) is False

    # During 00:00-01:59 UTC sync window: 30-min TTL.
    now_during = datetime(2026, 12, 22, 0, 45, 0, tzinfo=UTC)
    assert is_bundle_fresh(datetime(2026, 12, 22, 0, 20, 0, tzinfo=UTC), now_during) is True
    assert is_bundle_fresh(datetime(2026, 12, 22, 0, 10, 0, tzinfo=UTC), now_during) is False


def test_encode_compact_candle_flags() -> None:
    plain = Candle(time=1, open=86.4000015258789, high=3, low=1, close=2.5, volume=10.4)
    assert encode_compact_candle(plain) == [1, 86.4, 3, 1, 2.5, 10]

    sub_cent = Candle(time=1, open=0.000123456, high=0.0002, low=0.0001, close=0.00015, volume=0.5)
    assert encode_compact_candle(sub_cent) == [1, 0.00012346, 0.0002, 0.0001, 0.00015, 0.5]

    flagged = Candle(
        time=1,
        open=2,
        high=3,
        low=1,
        close=2.5,
        volume=10,
        flags=["synthetic_ohlc", "roll_suspect"],
    )
    assert encode_compact_candle(flagged) == [1, 2, 3, 1, 2.5, 10, 3]


@pytest.mark.asyncio
async def test_bundle_single_flight_and_zero_upstream_calls() -> None:
    _, specs = resolve_bundle_scope("tab:crypto_etfs")
    # Populate all except the last symbol so missing_symbols is verified.
    present_specs = specs[:-1]
    missing_symbol = specs[-1].symbol
    snapshots = {
        s.symbol.upper(): _make_snapshot(
            s.symbol,
            flags=["synthetic_ohlc"] if i == 0 else None,
        )
        for i, s in enumerate(present_specs)
    }
    candle_store = _FakeCandleStore(snapshots, delay_s=0.01)
    bundle_store = _FakeBundleStore()
    clock_now = datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC)
    svc = MarketService(
        providers={},
        candle_store=candle_store,
        bundle_store=bundle_store,
        utc_clock=lambda: clock_now,
    )

    blob1, blob2 = await asyncio.gather(
        svc.get_candles_bundle("tab:crypto_etfs"),
        svc.get_candles_bundle("tab:crypto_etfs"),
    )
    assert blob1.etag == blob2.etag
    assert bundle_store.save_calls == 1
    assert len(candle_store.load_calls) == len(specs)

    decoded = json.loads(gzip.decompress(blob1.payload_gz).decode("utf-8"))
    assert decoded["scope"] == "tab:crypto_etfs"
    assert decoded["symbol_count"] == len(present_specs)
    assert decoded["missing_symbols"] == [missing_symbol]
    first_sym = present_specs[0].symbol
    assert decoded["assets"][first_sym]["c"][0][-1] == 1  # synthetic_ohlc bit


@pytest.mark.asyncio
async def test_bundle_degraded_build_not_persisted_and_refresh_cooldown() -> None:
    _, specs = resolve_bundle_scope("tab:crypto_etfs")
    # Less than 50% present -> served to caller, not written to persistent store.
    tiny_snaps = {specs[0].symbol.upper(): _make_snapshot(specs[0].symbol)}
    bundle_store = _FakeBundleStore()
    now_mono = [100.0]
    svc = MarketService(
        providers={},
        candle_store=_FakeCandleStore(tiny_snaps),
        bundle_store=bundle_store,
        utc_clock=lambda: datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC),
        monotonic_clock=lambda: now_mono[0],
        bundle_refresh_cooldown_seconds=60,
    )
    blob = await svc.get_candles_bundle("tab:crypto_etfs")
    assert bundle_store.save_calls == 0
    assert json.loads(gzip.decompress(blob.payload_gz))["symbol_count"] == 1

    # Now populate all specs and test force_refresh cooldown.
    full_snaps = {s.symbol.upper(): _make_snapshot(s.symbol) for s in specs}
    svc_full = MarketService(
        providers={},
        candle_store=_FakeCandleStore(full_snaps),
        bundle_store=bundle_store,
        utc_clock=lambda: datetime(2026, 12, 22, 6, 0, 0, tzinfo=UTC),
        monotonic_clock=lambda: now_mono[0],
        bundle_refresh_cooldown_seconds=60,
    )
    first = await svc_full.get_candles_bundle("tab:crypto_etfs")
    assert bundle_store.save_calls == 1

    # Forced refresh inside 60s window after first forced refresh hits cooldown.
    forced1 = await svc_full.get_candles_bundle("tab:crypto_etfs", force_refresh=True)
    assert bundle_store.save_calls == 2
    assert forced1.etag != first.etag

    now_mono[0] = 120.0
    forced2 = await svc_full.get_candles_bundle("tab:crypto_etfs", force_refresh=True)
    assert bundle_store.save_calls == 2
    assert forced2.etag == forced1.etag

    now_mono[0] = 165.0
    forced3 = await svc_full.get_candles_bundle("tab:crypto_etfs", force_refresh=True)
    assert bundle_store.save_calls == 3
    assert forced3.etag != forced1.etag


def test_bundle_endpoint_gzip_etag_304_and_errors() -> None:
    _, specs = resolve_bundle_scope("tab:crypto_etfs")
    snaps = {s.symbol.upper(): _make_snapshot(s.symbol) for s in specs}
    bundle_store = _FakeBundleStore()
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test"),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(500))
            ),
            candle_store=_FakeCandleStore(snaps),
            bundle_store=bundle_store,
        )
    )

    with TestClient(app) as client:
        bad = client.get("/api/v1/markets/candles/bundle", params={"scope": "index:NOPE"})
        assert bad.status_code == 404
        assert bad.json()["detail"]["code"] == "INVALID_BUNDLE_SCOPE"

        empty = client.get("/api/v1/markets/candles/bundle", params={"scope": "tab:commodities"})
        assert empty.status_code == 503
        assert empty.json()["detail"]["code"] == "HISTORY_UNAVAILABLE"

        res_gz = client.get(
            "/api/v1/markets/candles/bundle",
            params={"scope": "tab:crypto_etfs"},
            headers={"Accept-Encoding": "gzip"},
        )
        assert res_gz.status_code == 200
        assert res_gz.headers["content-encoding"] == "gzip"
        assert "ETag" in res_gz.headers
        assert "X-Bundle-Built-At" in res_gz.headers
        body_gz = res_gz.json()
        assert body_gz["symbol_count"] == len(specs)
        assert body_gz["interval"] == "1D"

        res_plain = client.get(
            "/api/v1/markets/candles/bundle",
            params={"scope": "tab:crypto_etfs"},
            headers={"Accept-Encoding": "identity"},
        )
        assert res_plain.status_code == 200
        assert "content-encoding" not in res_plain.headers
        assert res_plain.json() == body_gz

        etag = res_gz.headers["etag"]
        res_304 = client.get(
            "/api/v1/markets/candles/bundle",
            params={"scope": "tab:crypto_etfs"},
            headers={"If-None-Match": f"W/{etag}"},
        )
        assert res_304.status_code == 304
        assert res_304.headers["etag"] == etag


def test_bundle_multipart_slicing_and_bounds() -> None:
    _, specs = resolve_bundle_scope("tab:crypto_etfs")
    snaps = {s.symbol.upper(): _make_snapshot(s.symbol) for s in specs}
    bundle_store = _FakeBundleStore()
    app = authenticate_test_app(
        create_app(
            settings=Settings(app_env="test", bundle_part_size=5),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(500))
            ),
            candle_store=_FakeCandleStore(snaps),
            bundle_store=bundle_store,
        )
    )
    expected_parts = (len(specs) + 4) // 5

    with TestClient(app) as client:
        seen_symbols: set[str] = set()
        for part in range(expected_parts):
            res = client.get(
                "/api/v1/markets/candles/bundle",
                params={"scope": "tab:crypto_etfs", "part": part},
            )
            assert res.status_code == 200
            body = res.json()
            assert body["part"] == part
            assert body["total_parts"] == expected_parts
            assert body["total_scope_symbols"] == len(specs)
            seen_symbols.update(body["assets"].keys())
        assert seen_symbols == {s.symbol for s in specs}
        assert set(bundle_store.blobs.keys()) == {
            f"tab:crypto_etfs__p{p}of{expected_parts}" for p in range(expected_parts)
        }

        oob = client.get(
            "/api/v1/markets/candles/bundle",
            params={"scope": "tab:crypto_etfs", "part": expected_parts},
        )
        assert oob.status_code == 404
        assert oob.json()["detail"]["code"] == "INVALID_BUNDLE_SCOPE"
