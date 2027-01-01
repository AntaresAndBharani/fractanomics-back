from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.ibkr_flex import IbkrFlexClient
from app.storage.auth_store import LocalFileAuthStore
from app.storage.ibkr_store import LocalFileIbkrStore
from app.storage.portfolio_store import LocalFilePortfolioStore
from tests.test_ibkr_flex import SAMPLE_FLEX_XML


async def _seed_user_and_login(
    tmp_path: Path,
    *,
    encryption_key: str,
    max_upload_bytes: int = 10_485_760,
    sync_cooldown_seconds: int = 60,
    flex_handler: object | None = None,
) -> tuple[TestClient, httpx.AsyncClient]:
    from app.services.auth_service import AuthService

    auth_store = LocalFileAuthStore(tmp_path / "auth", prefix="test")
    auth_service = AuthService(store=auth_store)
    await auth_service.seed_user(
        username="antares",
        email="antares@example.com",
        password="Str0ng!Password#2026",
    )
    settings = Settings(
        app_env="test",
        cors_origins=["http://testserver"],
        app_public_base_url="http://testserver",
        history_local_dir=str(tmp_path / "history"),
        portfolio_local_dir=str(tmp_path / "portfolio"),
        auth_local_dir=str(tmp_path / "auth"),
        ibkr_local_dir=str(tmp_path / "ibkr"),
        ibkr_encryption_key=encryption_key,
        ibkr_max_upload_bytes=max_upload_bytes,
        ibkr_sync_cooldown_seconds=sync_cooldown_seconds,
    )

    def default_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/SendRequest"):
            return httpx.Response(
                200,
                content=(
                    b"<FlexStatementResponse><Status>Success</Status>"
                    b"<ReferenceCode>REF999</ReferenceCode></FlexStatementResponse>"
                ),
            )
        if request.url.path.endswith("/GetStatement"):
            return httpx.Response(200, content=SAMPLE_FLEX_XML)
        return httpx.Response(200, json={"quotes": []})

    transport = httpx.MockTransport(flex_handler or default_handler)  # type: ignore[arg-type]
    http_client = httpx.AsyncClient(transport=transport)
    flex_client = IbkrFlexClient(
        base_url="https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
        http_client=http_client,
        poll_max_attempts=2,
        poll_base_delay_seconds=0.01,
    )
    app = create_app(
        settings=settings,
        http_client=http_client,
        portfolio_store=LocalFilePortfolioStore(tmp_path / "portfolio", prefix="test"),
        auth_store=auth_store,
        ibkr_store=LocalFileIbkrStore(tmp_path / "ibkr", prefix="test"),
        ibkr_flex_client=flex_client,
    )
    client = TestClient(app)
    resp = client.post(
        "/api/v1/auth/login",
        json={"username": "antares", "password": "Str0ng!Password#2026"},
        headers={"Origin": "http://testserver"},
    )
    assert resp.status_code == 200
    return client, http_client


async def test_ibkr_routes_require_auth_and_csrf(tmp_path: Path) -> None:
    key = Fernet.generate_key().decode("ascii")
    client, http_client = await _seed_user_and_login(tmp_path, encryption_key=key)
    try:
        unauth = TestClient(client.app)
        r = unauth.get("/api/v1/ibkr/status")
        assert r.status_code == 401
        assert r.json()["detail"]["code"] == "AUTH_REQUIRED"

        # CSRF rejected on mutating route
        r_csrf = client.post(
            "/api/v1/ibkr/sync",
            headers={"Origin": "https://evil.example"},
        )
        assert r_csrf.status_code == 403
        assert r_csrf.json()["detail"]["code"] == "CSRF_REJECTED"
    finally:
        await http_client.aclose()


async def test_ibkr_connect_sync_cooldown_and_disconnect(tmp_path: Path) -> None:
    key = Fernet.generate_key().decode("ascii")
    client, http_client = await _seed_user_and_login(
        tmp_path,
        encryption_key=key,
        sync_cooldown_seconds=60,
    )
    try:
        status0 = client.get("/api/v1/ibkr/status")
        assert status0.status_code == 200
        assert status0.headers["cache-control"] == "no-store"
        assert status0.json()["connected"] is False
        assert status0.json()["encryption_configured"] is True

        assert client.get("/api/v1/ibkr/snapshot").status_code == 404

        save = client.put(
            "/api/v1/ibkr/connection",
            json={
                "flex_token": "MY-LIVE-FLEX-TOKEN-7788",
                "query_id": "1048291",
                "token_expires_at": "2027-12-29",
                "test_sync": True,
            },
            headers={"Origin": "http://testserver"},
        )
        assert save.status_code == 200
        body = save.json()
        assert body["status"]["connected"] is True
        assert body["status"]["token_hint"] == "••••7788"
        assert "MY-LIVE-FLEX-TOKEN-7788" not in save.text
        assert len(body["snapshot"]["accounts"]) == 2
        positions = body["snapshot"]["accounts"][0]["positions"]
        nvda = next(p for p in positions if p["ibkr_symbol"] == "NVDA")
        opt = next(p for p in positions if p["asset_category"] == "OPT")
        assert nvda["mapped"] is True
        assert nvda["portal_symbol"] == "NVDA"
        assert opt["mapped"] is False

        # Immediate manual sync hits cooldown (429)
        r_cool = client.post("/api/v1/ibkr/sync", headers={"Origin": "http://testserver"})
        assert r_cool.status_code == 429
        assert r_cool.json()["detail"]["code"] == "RATE_LIMITED"
        assert "retry-after" in r_cool.headers

        # Disconnect deleting snapshot
        r_del = client.delete(
            "/api/v1/ibkr/connection?delete_snapshot=true",
            headers={"Origin": "http://testserver"},
        )
        assert r_del.status_code == 200
        assert r_del.json()["connected"] is False
        assert r_del.json()["has_snapshot"] is False
    finally:
        await http_client.aclose()


async def test_ibkr_xml_upload_and_missing_encryption_key(tmp_path: Path) -> None:
    client, http_client = await _seed_user_and_login(
        tmp_path,
        encryption_key="",
        max_upload_bytes=5_000,
    )
    try:
        # Saving Flex token fails closed when encryption key is missing
        r_fail = client.put(
            "/api/v1/ibkr/connection",
            json={"flex_token": "TOKEN1234", "query_id": "1048291", "test_sync": False},
            headers={"Origin": "http://testserver"},
        )
        assert r_fail.status_code == 503
        assert r_fail.json()["detail"]["code"] == "IBKR_ENCRYPTION_NOT_CONFIGURED"

        # Oversized XML rejected with 413
        r_big = client.post(
            "/api/v1/ibkr/import-xml",
            content=b"<FlexQueryResponse>" + (b"x" * 6_000) + b"</FlexQueryResponse>",
            headers={"Origin": "http://testserver", "Content-Type": "application/xml"},
        )
        assert r_big.status_code == 413
        assert r_big.json()["detail"]["code"] == "PAYLOAD_TOO_LARGE"

        # Valid XML upload succeeds without encryption key
        r_ok = client.post(
            "/api/v1/ibkr/import-xml",
            content=SAMPLE_FLEX_XML,
            headers={"Origin": "http://testserver", "Content-Type": "application/xml"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["status"]["has_snapshot"] is True
        assert r_ok.json()["status"]["last_sync_source"] == "xml_upload"
    finally:
        await http_client.aclose()


def test_create_app_silences_httpx_info_logging_to_protect_flex_token(tmp_path: Path) -> None:
    import logging

    logging.getLogger("httpx").setLevel(logging.INFO)
    settings = Settings(
        app_env="test",
        history_local_dir=str(tmp_path / "history"),
        portfolio_local_dir=str(tmp_path / "portfolio"),
        auth_local_dir=str(tmp_path / "auth"),
    )
    create_app(settings=settings)
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING


async def test_ibkr_symbol_resolution_prefers_exchange_match_and_tracks_missing_cost(
    tmp_path: Path,
) -> None:
    from app.providers.ibkr_flex import IbkrFlexClient
    from app.providers.yahoo import YahooSearchHit
    from app.services.ibkr_service import IbkrService
    from app.storage.ibkr_store import IbkrCrypto, LocalFileIbkrStore

    class _MockYahoo:
        async def search_instruments(self, query: str, *, limit: int = 8) -> list[YahooSearchHit]:
            if "RACE" in query or "NL0011585146" in query:
                return [
                    YahooSearchHit(
                        symbol="RACE.MI", name="Ferrari NV", quote_type="EQUITY", exchange="MIL"
                    ),
                    YahooSearchHit(
                        symbol="RACE", name="Ferrari NV", quote_type="EQUITY", exchange="NYQ"
                    ),
                ]
            if "IGLN" in query or "IE00B4ND3602" in query:
                return [
                    YahooSearchHit(
                        symbol="PHYMF",
                        name="iShares Physical Gold ETC",
                        quote_type="ETF",
                        exchange="PNK",
                    ),
                    YahooSearchHit(
                        symbol="IGLN.DE",
                        name="iShares Physical Gold ETC",
                        quote_type="ETF",
                        exchange="GER",
                    ),
                ]
            return []

    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U1234567" fromDate="20261201" toDate="20261231">
      <OpenPositions>
        <OpenPosition symbol="IGLN" description="ISHARES GOLD" assetCategory="ETF"
          listingExchange="FWB2" isin="IE00B4ND3602" currency="EUR"
          position="10" markPrice="68.75" positionValue="687.50"
          fxRateToBase="1.0" levelOfDetail="SUMMARY" />
        <OpenPosition symbol="RACE" description="FERRARI NV" assetCategory="STK"
          listingExchange="NYSE" isin="NL0011585146" currency="USD"
          position="1" markPrice="400.0" positionValue="400.0"
          costBasisPrice="350.0" costBasisMoney="350.0" fifoPnlUnrealized="50.0"
          fxRateToBase="0.94" levelOfDetail="SUMMARY" />
      </OpenPositions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>
"""
    http_client = httpx.AsyncClient()
    try:
        svc = IbkrService(
            store=LocalFileIbkrStore(tmp_path / "ibkr"),
            crypto=IbkrCrypto(""),
            flex_client=IbkrFlexClient(
                base_url="https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService",
                http_client=http_client,
            ),
            yahoo_provider=_MockYahoo(),  # type: ignore[arg-type]
        )
        res = await svc.import_xml("user-1", xml)
    finally:
        await http_client.aclose()

    acct = res.snapshot.accounts[0]
    assert acct.summary.base_currency == "EUR"
    assert acct.summary.cost_basis_positions_count == 1
    assert acct.summary.missing_cost_basis_count == 1
    # Only RACE (with cost basis) contributes to unrealized P&L
    assert acct.summary.unrealized_pnl_base == pytest.approx(50.0 * 0.94)
    assert acct.summary.unrealized_pnl_pct == pytest.approx((50.0 / 350.0) * 100.0)

    by_ibkr = {p.ibkr_symbol: p for p in acct.positions}
    assert by_ibkr["RACE"].portal_symbol == "RACE"
    assert by_ibkr["IGLN"].portal_symbol == "IGLN.DE"
    assert by_ibkr["IGLN"].cost_basis_available is False
    assert by_ibkr["IGLN"].unrealized_pnl_base == 0.0
