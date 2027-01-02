from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.storage import LocalFilePortfolioStore, NullPortfolioStore
from tests.auth_helpers import authenticate_test_app

VALID_KEY = "fk_test_9xP4mQ2vR8nK7wB1zL6cT3yH5dJ0sA4e"


def _portfolio_payload(
    *,
    intervals: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    now_iso = "2026-12-16T10:00:00Z"
    default_intervals: list[dict[str, object]] = [
        {
            "interval_id": "iv-us500-1",
            "symbol": "us500",
            "strategy_id": "norm200_1s",
            "strategy_params": {
                "allocation": 1000.0,
                "fee_pct": 0.05,
                "sl_pct": 50.0,
                "time_stop_bars": 252,
                "re_arm_depth": 1.5,
            },
            "added_at": "2026-08-10",
            "removed_at": None,
            "status": "ACTIVE",
            "exit_price_override": None,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
    ]
    return {
        "schema_version": 1,
        "updated_at": now_iso,
        "intervals": default_intervals if intervals is None else intervals,
    }


def _make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})))


async def test_portfolio_key_validation_never_echoes_secret() -> None:
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(),
            portfolio_store=NullPortfolioStore(),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Missing key
        res_missing = await client.post("/api/v1/portfolio/import-legacy")
        assert res_missing.status_code == 400
        assert res_missing.json()["detail"]["code"] == "INVALID_PORTFOLIO_KEY"

        # Weak / low-entropy key
        weak_key = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        res_weak = await client.post(
            "/api/v1/portfolio/import-legacy", headers={"X-Portfolio-Key": weak_key}
        )
        assert res_weak.status_code == 400
        assert res_weak.json()["detail"]["code"] == "INVALID_PORTFOLIO_KEY"
        assert weak_key not in res_weak.text

        # Whitespace or disallowed char key must NOT be echoed
        bad_key = "short_secret_key_with$chars "
        res_bad = await client.post(
            "/api/v1/portfolio/import-legacy", headers={"X-Portfolio-Key": bad_key}
        )
        assert res_bad.status_code == 400
        assert bad_key.strip() not in res_bad.text


async def test_portfolio_null_store_returns_503() -> None:
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(),
            portfolio_store=NullPortfolioStore(),
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.get("/api/v1/portfolio", headers={"X-Portfolio-Key": VALID_KEY})
        assert res.status_code == 503
        assert res.json()["detail"]["code"] == "PORTFOLIO_STORAGE_UNAVAILABLE"


async def test_portfolio_crud_cas_etag_and_hashed_storage(tmp_path: Path) -> None:
    store = LocalFilePortfolioStore(base_dir=tmp_path, prefix="cert")
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(),
            portfolio_store=store,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 404 before initial PUT
        res_get_missing = await client.get(
            "/api/v1/portfolio", headers={"X-Portfolio-Key": VALID_KEY}
        )
        assert res_get_missing.status_code == 404
        assert res_get_missing.json()["detail"]["code"] == "PORTFOLIO_NOT_FOUND"

        # Missing If-Match on PUT -> 400
        res_no_match = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY},
            json=_portfolio_payload(),
        )
        assert res_no_match.status_code == 400
        assert res_no_match.json()["detail"]["code"] == "INVALID_IF_MATCH"

        # Create with If-Match: 0 -> 200 + ETag "1" + Cache-Control: no-store
        res_create = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "0"},
            json=_portfolio_payload(),
        )
        assert res_create.status_code == 200
        assert res_create.headers.get("etag") == '"1"'
        assert res_create.headers.get("cache-control") == "no-store"
        body = res_create.json()
        assert body["version"] == "1"
        assert body["portfolio"]["intervals"][0]["symbol"] == "US500"

        # Stored filename uses SHA-256 digest bound to account ID, never plaintext key/user_id
        from app.auth.security import account_portfolio_key_hash
        from tests.auth_helpers import TEST_AUTH_USER

        expected_hash = account_portfolio_key_hash(TEST_AUTH_USER.user_id)
        stored_file = tmp_path / "cert" / "portfolios" / f"{expected_hash}.json"
        assert stored_file.exists()
        assert TEST_AUTH_USER.user_id not in stored_file.read_text(encoding="utf-8")

        # GET returns created portfolio + ETag
        res_get = await client.get("/api/v1/portfolio", headers={"X-Portfolio-Key": VALID_KEY})
        assert res_get.status_code == 200
        assert res_get.headers.get("etag") == '"1"'
        assert res_get.headers.get("cache-control") == "no-store"
        assert res_get.json()["version"] == "1"

        # Update with weak ETag W/"1" -> version 2
        closed_payload = _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "removed_at": "2026-12-16",
                    "status": "CLOSED",
                    "exit_price_override": 6893.46,
                }
            ]
        )
        res_update = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": 'W/"1"'},
            json=closed_payload,
        )
        assert res_update.status_code == 200
        assert res_update.headers.get("etag") == '"2"'
        assert res_update.json()["version"] == "2"

        # Malformed If-Match -> 400 (and direct unit check for non-ASCII digits)
        res_bad_match = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "abc"},
            json=closed_payload,
        )
        assert res_bad_match.status_code == 400
        assert res_bad_match.json()["detail"]["code"] == "INVALID_IF_MATCH"
        from app.services.portfolio_service import InvalidIfMatchError, parse_if_match_version

        with pytest.raises(InvalidIfMatchError):
            parse_if_match_version("²")

        # Stale If-Match: "1" -> 409 Conflict
        res_conflict = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "1"},
            json=closed_payload,
        )
        assert res_conflict.status_code == 409
        assert res_conflict.json()["detail"]["code"] == "PORTFOLIO_CONFLICT"


@pytest.mark.parametrize(
    "bad_payload",
    [
        # Invalid symbol syntax
        _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "symbol": "INVALID$SYMBOL",
                }
            ]
        ),
        # Invalid calendar date
        _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "added_at": "2026-02-30",
                }
            ]
        ),
        # CLOSED missing removed_at
        _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "status": "CLOSED",
                    "removed_at": None,
                }
            ]
        ),
        # ACTIVE with exit_price_override
        _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "exit_price_override": 6500.0,
                }
            ]
        ),
        # removed_at < added_at
        _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "status": "CLOSED",
                    "added_at": "2026-10-01",
                    "removed_at": "2026-09-01",
                }
            ]
        ),
        # Two ACTIVE intervals for same symbol
        _portfolio_payload(
            intervals=[
                _portfolio_payload()["intervals"][0],  # type: ignore[index]
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-us500-2",
                    "added_at": "2026-09-01",
                },
            ]
        ),
        # Overlapping closed + active intervals
        _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-closed",
                    "status": "CLOSED",
                    "added_at": "2026-06-01",
                    "removed_at": "2026-08-10",
                },
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-active",
                    "added_at": "2026-08-10",
                },
            ]
        ),
        # Overlapping closed + closed intervals
        _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-c1",
                    "status": "CLOSED",
                    "added_at": "2026-06-01",
                    "removed_at": "2026-07-01",
                },
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-c2",
                    "status": "CLOSED",
                    "added_at": "2026-07-01",
                    "removed_at": "2026-08-01",
                },
            ]
        ),
        # Duplicate interval_id
        _portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-dup",
                    "symbol": "US500",
                },
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-dup",
                    "symbol": "US100",
                },
            ]
        ),
        # Extra forbidden field
        {
            **_portfolio_payload(),
            "unexpected": True,
        },
    ],
)
async def test_portfolio_payload_invariant_rejections(
    tmp_path: Path, bad_payload: dict[str, object]
) -> None:
    store = LocalFilePortfolioStore(base_dir=tmp_path, prefix="test")
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(),
            portfolio_store=store,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "0"},
            json=bad_payload,
        )
        assert res.status_code == 422
        assert res.json()["detail"]["code"] == "INVALID_PORTFOLIO_PAYLOAD"


async def test_portfolio_payload_size_limit_and_cors_preflight(tmp_path: Path) -> None:
    store = LocalFilePortfolioStore(base_dir=tmp_path, prefix="test")
    app = authenticate_test_app(
        create_app(
            settings=Settings(
                _env_file=None,
                app_env="test",
                cors_origins=["http://localhost:5173"],
                portfolio_max_bytes=512,
            ),
            http_client=_make_client(),
            portfolio_store=store,
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # CORS preflight allows PUT + X-Portfolio-Key + If-Match and exposes ETag
        preflight = await client.options(
            "/api/v1/portfolio",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "PUT",
                "Access-Control-Request-Headers": "X-Portfolio-Key, If-Match, Content-Type",
            },
        )
        assert preflight.status_code == 200
        assert "PUT" in preflight.headers.get("access-control-allow-methods", "")

        # Actual cross-origin PUT includes Access-Control-Expose-Headers: ETag
        cross_put = await client.put(
            "/api/v1/portfolio",
            headers={
                "Origin": "http://localhost:5173",
                "X-Portfolio-Key": VALID_KEY,
                "If-Match": "0",
            },
            json=_portfolio_payload(intervals=[]),
        )
        assert cross_put.status_code == 200
        assert "ETag" in cross_put.headers.get("access-control-expose-headers", "")

        # Content-Length limit
        oversized = json.dumps(
            _portfolio_payload(
                intervals=[
                    {
                        **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                        "interval_id": f"iv-{idx}",
                        "added_at": f"2020-01-{idx + 10:02d}",
                        "removed_at": f"2020-01-{idx + 10:02d}",
                        "status": "CLOSED",
                    }
                    for idx in range(5)
                ]
            )
        ).encode("utf-8")
        assert len(oversized) > 512

        res_cl = await client.put(
            "/api/v1/portfolio",
            headers={
                "X-Portfolio-Key": VALID_KEY,
                "If-Match": "0",
                "Content-Type": "application/json",
            },
            content=oversized,
        )
        assert res_cl.status_code == 413
        assert res_cl.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"

        # Streaming chunked limit without Content-Length
        async def chunk_stream() -> object:
            for offset in range(0, len(oversized), 128):
                yield oversized[offset : offset + 128]

        res_stream = await client.put(
            "/api/v1/portfolio",
            headers={
                "X-Portfolio-Key": VALID_KEY,
                "If-Match": "0",
                "Content-Type": "application/json",
            },
            content=chunk_stream(),  # type: ignore[arg-type]
        )
        assert res_stream.status_code == 413
        assert res_stream.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"

        # Reject NaN/Infinity floats
        nan_bytes = json.dumps(
            {
                "schema_version": 1,
                "updated_at": datetime(2026, 12, 16, tzinfo=UTC).isoformat(),
                "intervals": [],
            }
        ).encode("utf-8")
        assert len(nan_bytes) < 512
        bad_nan = (
            b'{"schema_version":1,"updated_at":"2026-12-16T00:00:00Z","intervals":[{"interval_id":"a",'
            b'"symbol":"US500","strategy_id":"norm200_1s","strategy_params":{"allocation":NaN,'
            b'"fee_pct":0,"sl_pct":50,"time_stop_bars":252,"re_arm_depth":1.5},"added_at":"2026-08-01",'
            b'"status":"ACTIVE","created_at":"2026-12-16T00:00:00Z","updated_at":"2026-12-16T00:00:00Z"}]}'
        )
        res_nan = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "0"},
            content=bad_nan,
        )
        assert res_nan.status_code == 422
        assert res_nan.json()["detail"]["code"] == "INVALID_PORTFOLIO_PAYLOAD"


async def test_portfolio_workspace_pinned_and_custom_instruments_roundtrip(tmp_path: Path) -> None:
    store = LocalFilePortfolioStore(base_dir=tmp_path, prefix="test")
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200))
            ),
            portfolio_store=store,
        )
    )
    payload = {
        **_portfolio_payload(
            intervals=[
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-argt-1",
                    "symbol": "ARGT",
                },
                {
                    **_portfolio_payload()["intervals"][0],  # type: ignore[index]
                    "interval_id": "iv-ibex-1",
                    "symbol": "IBEX35",
                },
            ]
        ),
        "pinned_symbols": ["US500", "IBEX35", "ARGT", "ibex35"],
        "custom_instruments": [
            {
                "symbol": "ARGT",
                "name": "Global X MSCI Argentina ETF",
                "category": "ETF",
                "group": "etfs",
                "asset_class": "etf",
                "currency": "USD",
                "decimals": 2,
                "provider": "yahoo",
                "upstream_symbol": "ARGT",
            }
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "0"},
            json=payload,
        )
        assert res.status_code == 200
        body = res.json()
        assert body["portfolio"]["schema_version"] == 1
        assert body["portfolio"]["pinned_symbols"] == ["US500", "IBEX35", "ARGT"]
        assert body["portfolio"]["custom_instruments"][0]["symbol"] == "ARGT"
        assert [i["symbol"] for i in body["portfolio"]["intervals"]] == ["ARGT", "IBEX35"]
        assert body["portfolio"]["watchlists"] == []


async def test_portfolio_watchlists_roundtrip_and_invariants(tmp_path: Path) -> None:
    store = LocalFilePortfolioStore(base_dir=tmp_path, prefix="test")
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200))
            ),
            portfolio_store=store,
        )
    )
    valid_payload = {
        **_portfolio_payload(),
        "pinned_symbols": ["US500", "BTCUSD"],
        "watchlists": [
            {
                "id": "default",
                "name": "  Pinned  ",
                "symbols": ["US500", "btcusd", "US500"],
                "is_default": True,
            },
            {
                "id": "wl_macro-1",
                "name": "Macro & Metals",
                "symbols": ["XAUUSD", "XAGUSD", "ng=f"],
                "is_default": False,
            },
        ],
    }

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        res = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "0"},
            json=valid_payload,
        )
        assert res.status_code == 200
        etag = res.headers["etag"]
        saved = res.json()["portfolio"]
        assert saved["schema_version"] == 1
        assert saved["watchlists"] == [
            {
                "id": "default",
                "name": "Pinned",
                "symbols": ["US500", "BTCUSD"],
                "rules": [],
                "is_default": True,
            },
            {
                "id": "wl_macro-1",
                "name": "Macro & Metals",
                "symbols": ["XAUUSD", "XAGUSD", "NG=F"],
                "rules": [],
                "is_default": False,
            },
        ]

        get_res = await client.get("/api/v1/portfolio", headers={"X-Portfolio-Key": VALID_KEY})
        assert get_res.status_code == 200
        assert get_res.json()["portfolio"]["watchlists"] == saved["watchlists"]

        # Persist large watchlist (>100 symbols) and live index rules
        rules_res = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": etag},
            json={
                **_portfolio_payload(),
                "watchlists": [
                    {
                        "id": "default",
                        "name": "Pinned",
                        "symbols": [f"SYM{i}" for i in range(150)],
                        "rules": [
                            {
                                "index_id": "US500",
                                "mode": "top_pct",
                                "value": 25,
                                "excluded_symbols": ["tsla", "TSLA"],
                            },
                            {
                                "index_id": "IBEX35",
                                "mode": "all",
                                "value": None,
                                "excluded_symbols": [],
                            },
                        ],
                        "is_default": True,
                    }
                ],
            },
        )
        assert rules_res.status_code == 200
        etag = rules_res.headers["etag"]
        saved_rules_wl = rules_res.json()["portfolio"]["watchlists"][0]
        assert len(saved_rules_wl["symbols"]) == 150
        assert saved_rules_wl["rules"] == [
            {
                "index_id": "US500",
                "mode": "top_pct",
                "value": 25,
                "excluded_symbols": ["TSLA"],
            },
            {
                "index_id": "IBEX35",
                "mode": "all",
                "value": None,
                "excluded_symbols": [],
            },
        ]

        # Reject duplicate watchlist id
        dup_id_res = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": etag},
            json={
                **_portfolio_payload(),
                "watchlists": [
                    {"id": "dup", "name": "One", "symbols": [], "is_default": True},
                    {"id": "dup", "name": "Two", "symbols": [], "is_default": False},
                ],
            },
        )
        assert dup_id_res.status_code == 422

        # Reject case-insensitive duplicate watchlist name
        dup_name_res = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": etag},
            json={
                **_portfolio_payload(),
                "watchlists": [
                    {"id": "a", "name": "Macro", "symbols": [], "is_default": True},
                    {"id": "b", "name": "macro", "symbols": [], "is_default": False},
                ],
            },
        )
        assert dup_name_res.status_code == 422

        # Reject multiple default watchlists
        two_default_res = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": etag},
            json={
                **_portfolio_payload(),
                "watchlists": [
                    {"id": "a", "name": "One", "symbols": [], "is_default": True},
                    {"id": "b", "name": "Two", "symbols": [], "is_default": True},
                ],
            },
        )
        assert two_default_res.status_code == 422

        # Reject blank name, bad id, extra field, >20 lists, >1000 symbols, invalid rules
        for bad_watchlists in (
            [{"id": "a", "name": "   ", "symbols": [], "is_default": True}],
            [{"id": "bad id!", "name": "Valid", "symbols": [], "is_default": True}],
            [
                {
                    "id": "a",
                    "name": "Valid",
                    "symbols": [],
                    "is_default": True,
                    "color": "red",
                }
            ],
            [
                {"id": f"wl_{i}", "name": f"List {i}", "symbols": [], "is_default": i == 0}
                for i in range(21)
            ],
            [
                {
                    "id": "a",
                    "name": "Big",
                    "symbols": [f"SYM{i}" for i in range(1001)],
                    "is_default": True,
                }
            ],
            [{"id": "a", "name": "BadSym", "symbols": ["../bad"], "is_default": True}],
            [
                {
                    "id": "a",
                    "name": "BadRuleAllValue",
                    "symbols": [],
                    "rules": [{"index_id": "US500", "mode": "all", "value": 10}],
                    "is_default": True,
                }
            ],
            [
                {
                    "id": "a",
                    "name": "BadRulePct",
                    "symbols": [],
                    "rules": [{"index_id": "US500", "mode": "top_pct", "value": 101}],
                    "is_default": True,
                }
            ],
            [
                {
                    "id": "a",
                    "name": "BadRuleTopN",
                    "symbols": [],
                    "rules": [{"index_id": "US500", "mode": "top_n", "value": None}],
                    "is_default": True,
                }
            ],
            [
                {
                    "id": "a",
                    "name": "DupRuleIdx",
                    "symbols": [],
                    "rules": [
                        {"index_id": "US500", "mode": "top_n", "value": 5},
                        {"index_id": "US500", "mode": "top_n", "value": 10},
                    ],
                    "is_default": True,
                }
            ],
        ):
            bad_res = await client.put(
                "/api/v1/portfolio",
                headers={"X-Portfolio-Key": VALID_KEY, "If-Match": etag},
                json={**_portfolio_payload(), "watchlists": bad_watchlists},
            )
            assert bad_res.status_code == 422


@pytest.mark.asyncio
async def test_portfolio_persists_dca_weekly_interval(tmp_path: Path) -> None:
    store = LocalFilePortfolioStore(base_dir=tmp_path, prefix="cert")
    app = authenticate_test_app(
        create_app(
            settings=Settings(_env_file=None, app_env="test"),
            http_client=_make_client(),
            portfolio_store=store,
        )
    )
    now_iso = "2026-12-16T10:00:00Z"
    payload = _portfolio_payload(
        intervals=[
            {
                "interval_id": "iv-spy-dca-1",
                "symbol": "SPY",
                "strategy_id": "dca_weekly",
                "strategy_params": {
                    "allocation": 50.0,
                    "fee_pct": 0.1,
                },
                "added_at": "2026-08-10",
                "removed_at": None,
                "status": "ACTIVE",
                "exit_price_override": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
        ]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        put_res = await client.put(
            "/api/v1/portfolio",
            headers={"X-Portfolio-Key": VALID_KEY, "If-Match": "0"},
            json=payload,
        )
        assert put_res.status_code == 200
        saved = put_res.json()["portfolio"]["intervals"][0]
        assert saved["strategy_id"] == "dca_weekly"
        assert saved["strategy_params"]["allocation"] == 50.0
        assert saved["strategy_params"]["fee_pct"] == 0.1
        assert saved["strategy_params"]["sl_pct"] == 50.0
        assert saved["strategy_params"]["time_stop_bars"] == 252
