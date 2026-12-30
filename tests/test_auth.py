from __future__ import annotations

import asyncio
import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth.security import (
    InMemoryRateLimiter,
    PasswordPolicyError,
    account_portfolio_key_hash,
    validate_password_policy,
)
from app.cli import seed_user as seed_user_cli
from app.cli import set_password as set_password_cli
from app.config import Settings
from app.main import create_app
from app.models import PortfolioDocument
from app.services.auth_service import AuthService, UserNotFoundError
from app.storage.auth_store import (
    AuthStoreError,
    GcsAuthStore,
    LocalFileAuthStore,
    SessionRecord,
    UserRecord,
    VersionedRecord,
)
from app.storage.portfolio_store import LocalFilePortfolioStore


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, *, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class _BrokenAuthStore:
    def __init__(self, secret_marker: str) -> None:
        self._marker = secret_marker

    async def get_user_by_id(self, user_id: str) -> VersionedRecord[UserRecord] | None:
        raise AuthStoreError(f"internal path /var/secrets/{self._marker}")

    async def get_user_id_by_username(self, username: str) -> str | None:
        raise AuthStoreError(f"internal bucket {self._marker}")

    async def get_user_id_by_email(self, email: str) -> str | None:
        raise AuthStoreError(f"internal bucket {self._marker}")

    async def save_user(
        self, user: UserRecord, expected_version: str
    ) -> VersionedRecord[UserRecord]:
        raise AuthStoreError(f"internal bucket {self._marker}")

    async def save_username_index(self, username: str, user_id: str) -> None:
        raise AuthStoreError(f"internal bucket {self._marker}")

    async def save_email_index(self, email: str, user_id: str) -> None:
        raise AuthStoreError(f"internal bucket {self._marker}")

    async def get_session(self, token_hash: str) -> VersionedRecord[SessionRecord] | None:
        raise AuthStoreError(f"internal bucket {self._marker}")

    async def save_session(self, session: SessionRecord) -> None:
        raise AuthStoreError(f"internal bucket {self._marker}")

    async def delete_session(self, token_hash: str) -> None:
        raise AuthStoreError(f"internal bucket {self._marker}")


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        auth_local_dir=str(tmp_path / "auth"),
        portfolio_local_dir=str(tmp_path / "portfolio"),
        app_public_base_url="https://app.fractanomics.test",
        cors_origins=["https://app.fractanomics.test"],
        auth_max_failed_attempts=5,
        auth_lockout_seconds=900,
    )


def test_password_policy_rules() -> None:
    validate_password_policy("StrongPass123")
    for weak in ("short1A", "alllowercase123", "ALLUPPERCASE123", "NoDigitsHereABC"):
        with pytest.raises(PasswordPolicyError):
            validate_password_policy(weak)


def test_rate_limiter_bounds_and_recovers() -> None:
    clock = [100.0]
    limiter = InMemoryRateLimiter(
        max_attempts=2, window_seconds=60, max_keys=16, clock=lambda: clock[0]
    )
    assert limiter.check_and_record("ip:1") is None
    assert limiter.check_and_record("ip:1") is None
    retry = limiter.check_and_record("ip:1")
    assert retry is not None and retry >= 1
    clock[0] += 61.0
    assert limiter.check_and_record("ip:1") is None


async def test_seed_set_password_login_change_password_logout_all_lifecycle(
    tmp_path: Path,
) -> None:
    clock = _MutableClock(datetime(2026, 12, 28, 12, 0, tzinfo=UTC))
    store = LocalFileAuthStore(tmp_path / "auth", prefix="test")
    service = AuthService(store=store, clock=clock)

    seeded = await service.seed_user(username="testuser", email="testuser@example.com")
    # Idempotent re-seed without password returns the same account.
    seeded_again = await service.seed_user(username="testuser", email="testuser@example.com")
    assert seeded.user_id == seeded_again.user_id
    assert seeded.display_username == "testuser"

    # Weak password rejected by set_password and seed_user.
    with pytest.raises(PasswordPolicyError):
        await service.set_password(identifier="testuser", new_password="weak")
    with pytest.raises(PasswordPolicyError):
        await service.seed_user(username="otheruser", email="other@example.com", password="weak")

    # Nonexistent user raises UserNotFoundError.
    with pytest.raises(UserNotFoundError):
        await service.set_password(
            identifier="nobody@example.com", new_password="FirstStrongPassword1"
        )

    # set_password activates account so login works immediately.
    await service.set_password(identifier="testuser", new_password="FirstStrongPassword1")

    login1 = await service.authenticate(
        username="testuser",
        password="FirstStrongPassword1",
        remember_me=False,
    )
    login2 = await service.authenticate(
        username="TESTUSER",
        password="FirstStrongPassword1",
        remember_me=True,
    )
    assert login2.max_age_seconds > login1.max_age_seconds
    assert await service.get_authenticated_user(login1.raw_token) is not None
    assert await service.get_authenticated_user(login2.raw_token) is not None

    # Change password keeps current device active and revokes other devices.
    rotated = await service.change_password(
        user_id=seeded.user_id,
        current_password="FirstStrongPassword1",
        new_password="ChangedStrongPassword2",
        current_raw_token=login1.raw_token,
        remember_me=False,
    )
    assert await service.get_authenticated_user(login1.raw_token) is None
    assert await service.get_authenticated_user(login2.raw_token) is None
    assert await service.get_authenticated_user(rotated.raw_token) is not None

    # set_password via email revokes all existing sessions and clears lockouts.
    loaded = await store.get_user_by_id(seeded.user_id)
    assert loaded is not None
    await store.save_user(
        loaded.record.model_copy(
            update={
                "failed_login_attempts": 5,
                "locked_until": clock.now + timedelta(minutes=15),
            }
        ),
        expected_version=loaded.version,
    )
    updated = await service.set_password(
        identifier="testuser@example.com", new_password="CliResetPassword3"
    )
    assert updated.failed_login_attempts == 0
    assert updated.locked_until is None
    assert await service.get_authenticated_user(rotated.raw_token) is None

    relogin = await service.authenticate(
        username="testuser", password="CliResetPassword3", remember_me=False
    )
    assert await service.get_authenticated_user(relogin.raw_token) is not None

    # logout_all revokes current session too.
    await service.logout_all(seeded.user_id)
    assert await service.get_authenticated_user(relogin.raw_token) is None

    # seed_user with initial password allows immediate login.
    seeded_with_pw = await service.seed_user(
        username="directuser",
        email="direct@example.com",
        password="DirectSeedPassword1",
    )
    assert seeded_with_pw.username == "directuser"
    direct_login = await service.authenticate(
        username="directuser", password="DirectSeedPassword1", remember_me=False
    )
    assert direct_login.user.user_id == seeded_with_pw.user_id


def test_user_record_ignores_legacy_reset_fields() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    legacy = {
        "user_id": "usr_legacy",
        "username": "testuser",
        "display_username": "testuser",
        "email": "testuser@example.com",
        "password_hash": "$argon2id$test",
        "session_version": 2,
        "failed_login_attempts": 0,
        "locked_until": None,
        "reset_requests": [now.isoformat()],
        "active_reset_token_hash": "a" * 64,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    parsed = UserRecord.model_validate(legacy)
    assert parsed.user_id == "usr_legacy"
    assert parsed.session_version == 2


def test_cli_seed_user_and_set_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    auth_dir = tmp_path / "auth"
    monkeypatch.setenv("AUTH_LOCAL_DIR", str(auth_dir))
    monkeypatch.setenv("AUTH_GCS_BUCKET", "")
    monkeypatch.setenv("AUTH_GCS_PREFIX", "test")

    # --skip-password creates user with unusable random password.
    assert (
        seed_user_cli.main(
            ["--username", "cliuser", "--email", "cliuser@example.com", "--skip-password"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "User ready: username=cliuser email=cliuser@example.com" in out

    # set_password rejects mismatched interactive prompt.
    prompts = iter(["StrongPass123", "DifferentPass456"])
    monkeypatch.setattr("getpass.getpass", lambda _prompt: next(prompts))
    assert set_password_cli.main(["--username", "cliuser"]) == 1
    assert "do not match" in capsys.readouterr().err

    # set_password rejects nonexistent user.
    monkeypatch.setattr("sys.stdin", io.StringIO("StrongPass123\n"))
    assert set_password_cli.main(["--username", "missinguser", "--password-stdin"]) == 1
    assert "not found" in capsys.readouterr().err

    # set_password succeeds via --password-stdin and unlocks login.
    monkeypatch.setattr("sys.stdin", io.StringIO("CliPassword2026!\n"))
    assert set_password_cli.main(["--username", "cliuser", "--password-stdin"]) == 0
    assert "Password updated for username=cliuser" in capsys.readouterr().out

    store = LocalFileAuthStore(auth_dir, prefix="test")
    service = AuthService(store=store)
    login = asyncio.run(
        service.authenticate(username="cliuser", password="CliPassword2026!", remember_me=False)
    )
    assert login.user.username == "cliuser"

    # seed_user with --password-stdin sets password on new user immediately.
    monkeypatch.setattr("sys.stdin", io.StringIO("NewSeedPass2026!\n"))
    assert (
        seed_user_cli.main(
            ["--username", "cliuser2", "--email", "cliuser2@example.com", "--password-stdin"]
        )
        == 0
    )
    login2 = asyncio.run(
        service.authenticate(username="cliuser2", password="NewSeedPass2026!", remember_me=False)
    )
    assert login2.user.username == "cliuser2"


def test_api_gates_routes_and_handles_full_auth_flow(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    auth_store = LocalFileAuthStore(tmp_path / "auth", prefix="test")
    portfolio_store = LocalFilePortfolioStore(tmp_path / "portfolio", prefix="test")
    app = create_app(
        settings=cfg,
        auth_store=auth_store,
        portfolio_store=portfolio_store,
    )

    with TestClient(app) as client:
        # Public health probes stay open.
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/health").status_code == 200

        # Email reset routes have been removed.
        assert (
            client.post(
                "/api/v1/auth/forgot-password",
                json={"identifier": "testuser"},
                headers={"Origin": "https://app.fractanomics.test"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/auth/reset-password",
                json={"token": "x" * 32, "new_password": "Tr@dePassword2026"},
                headers={"Origin": "https://app.fractanomics.test"},
            ).status_code
            == 404
        )

        # Protected endpoints reject unauthenticated requests with 401 AUTH_REQUIRED.
        for path in (
            "/api/v1/auth/me",
            "/api/v1/markets/catalog",
            "/api/v1/markets/search?q=SPX",
            "/api/v1/markets",
            "/api/v1/markets/US500/candles?interval=1D",
            "/api/v1/markets/candles/bundle?scope=tab:indices",
            "/api/v1/portfolio",
        ):
            resp = client.get(path)
            assert resp.status_code == 401, path
            assert resp.json()["detail"]["code"] == "AUTH_REQUIRED"

        assert (
            client.post("/api/v1/strategies/buy-hold-horizons/stream", json={}).status_code == 401
        )
        assert client.post("/api/v1/strategies/recent-entries/stream", json={}).status_code == 401

        # Cross-origin mutation rejected with 403 CSRF_REJECTED.
        csrf_res = client.post(
            "/api/v1/auth/login",
            json={"username": "testuser", "password": "StrongPassword123"},
            headers={"Origin": "https://evil.example.com"},
        )
        assert csrf_res.status_code == 403
        assert csrf_res.json()["detail"]["code"] == "CSRF_REJECTED"

        # Seed user directly with initial password via app's auth service.
        user = asyncio.run(
            app.state.auth_service.seed_user(
                username="testuser",
                email="testuser@example.com",
                password="Tr@dePassword2026",
            )
        )

        # Login with wrong password fails 401; 5th failure locks account with 429.
        for _ in range(4):
            bad = client.post(
                "/api/v1/auth/login",
                json={"username": "testuser", "password": "WrongPassword123"},
                headers={"Origin": "https://app.fractanomics.test"},
            )
            assert bad.status_code == 401
        fifth = client.post(
            "/api/v1/auth/login",
            json={"username": "testuser", "password": "WrongPassword123"},
            headers={"Origin": "https://app.fractanomics.test"},
        )
        assert fifth.status_code == 401
        locked = client.post(
            "/api/v1/auth/login",
            json={"username": "testuser", "password": "Tr@dePassword2026"},
            headers={"Origin": "https://app.fractanomics.test"},
        )
        assert locked.status_code == 429
        assert locked.json()["detail"]["code"] == "ACCOUNT_LOCKED"

        # Unlock via CLI set_password service helper and log in.
        asyncio.run(
            app.state.auth_service.set_password(
                identifier="testuser", new_password="Tr@dePassword2026"
            )
        )

        login_res = client.post(
            "/api/v1/auth/login",
            json={"username": "testuser", "password": "Tr@dePassword2026", "remember_me": True},
            headers={"Origin": "https://app.fractanomics.test"},
        )
        assert login_res.status_code == 200
        assert login_res.json()["username"] == "testuser"
        assert "httponly" in login_res.headers["set-cookie"].lower()

        # Authenticated catalog & /auth/me succeed.
        assert client.get("/api/v1/auth/me").status_code == 200
        assert client.get("/api/v1/markets/catalog").status_code == 200

        # Account-owned portfolio & one-time legacy import.
        legacy_key = "LegacyPortfolioKey_1234567890_ABCDEF"
        from app.services.portfolio_service import validate_and_hash_key

        legacy_hash = validate_and_hash_key(legacy_key)
        sample_doc = PortfolioDocument(
            updated_at=datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
            pinned_symbols=["US500"],
        )
        asyncio.run(portfolio_store.save(legacy_hash, sample_doc, expected_version="0"))

        imp_res = client.post(
            "/api/v1/portfolio/import-legacy",
            headers={
                "X-Portfolio-Key": legacy_key,
                "Origin": "https://app.fractanomics.test",
            },
        )
        assert imp_res.status_code == 200
        assert imp_res.json()["imported"] is True
        assert imp_res.json()["portfolio"]["pinned_symbols"] == ["US500"]

        # Second import returns 409 because account portfolio already exists.
        imp_again = client.post(
            "/api/v1/portfolio/import-legacy",
            headers={
                "X-Portfolio-Key": legacy_key,
                "Origin": "https://app.fractanomics.test",
            },
        )
        assert imp_again.status_code == 409
        assert imp_again.json()["detail"]["code"] == "PORTFOLIO_ALREADY_EXISTS"

        # Account portfolio GET succeeds without X-Portfolio-Key header.
        pf_res = client.get("/api/v1/portfolio")
        assert pf_res.status_code == 200
        assert pf_res.json()["portfolio"]["pinned_symbols"] == ["US500"]
        assert account_portfolio_key_hash(user.user_id) != legacy_hash

        # Logout clears access.
        assert (
            client.post(
                "/api/v1/auth/logout",
                headers={"Origin": "https://app.fractanomics.test"},
            ).status_code
            == 200
        )
        assert client.get("/api/v1/auth/me").status_code == 401


def test_auth_storage_error_never_leaks_internal_details(tmp_path: Path) -> None:
    marker = "SUPER_SECRET_BUCKET_PATH_XYZ"
    cfg = _make_settings(tmp_path)
    app = create_app(settings=cfg, auth_store=_BrokenAuthStore(marker))  # type: ignore[arg-type]
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/auth/login",
            json={"username": "testuser", "password": "StrongPassword123"},
        )
        assert res.status_code == 503
        assert res.json()["detail"]["code"] == "AUTH_STORAGE_UNAVAILABLE"
        assert marker not in res.text


async def test_gcs_auth_store_cas_and_delete() -> None:
    objects: dict[str, tuple[bytes, int]] = {}
    gen_counter = 0

    def decoded_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gen_counter
        path = request.url.path
        if request.method == "GET" and "/download/storage/v1/b/" in path:
            obj_name = unquote(path.split("/o/", 1)[1])
            entry = objects.get(obj_name)
            if entry is None:
                return httpx.Response(404, text="No such object")
            data, gen = entry
            return httpx.Response(200, content=data, headers={"x-goog-generation": str(gen)})
        if request.method == "POST" and "/upload/storage/v1/b/" in path:
            obj_name = request.url.params["name"]
            expected = request.url.params["ifGenerationMatch"]
            current = objects.get(obj_name)
            current_gen = str(current[1]) if current else "0"
            if expected != current_gen:
                return httpx.Response(412, text="Precondition Failed")
            gen_counter += 1
            objects[obj_name] = (request.content, gen_counter)
            return httpx.Response(200, json={"generation": str(gen_counter)})
        if request.method == "DELETE" and "/storage/v1/b/" in path:
            obj_name = unquote(path.split("/o/", 1)[1])
            objects.pop(obj_name, None)
            return httpx.Response(204)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(decoded_handler)) as client:
        store = GcsAuthStore(
            client=client,
            bucket="fractanomics-auth-test",
            prefix="cert",
            access_token="static-test-token",
        )
        now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
        user = UserRecord(
            user_id="usr_1",
            username="testuser",
            display_username="testuser",
            email="testuser@example.com",
            password_hash="$argon2id$test",
            created_at=now,
            updated_at=now,
        )
        saved = await store.save_user(user, expected_version="0")
        assert saved.version == "1"
        loaded = await store.get_user_by_id("usr_1")
        assert loaded is not None and loaded.record.username == "testuser"
        await store.save_session(
            SessionRecord(
                token_hash="a" * 64,
                user_id="usr_1",
                session_version=1,
                created_at=now,
                expires_at=now + timedelta(hours=1),
            )
        )
        assert await store.get_session("a" * 64) is not None
        await store.delete_session("a" * 64)
        assert await store.get_session("a" * 64) is None


def test_csrf_rejects_spoofed_x_forwarded_host(tmp_path: Path) -> None:
    cfg = Settings(
        _env_file=None,
        app_env="cert",
        auth_local_dir=str(tmp_path / "auth"),
        app_public_base_url="https://app.fractanomics.test",
    )
    app = create_app(settings=cfg)
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/auth/login",
            json={"username": "testuser", "password": "StrongPassword123"},
            headers={
                "Origin": "https://evil.example.com",
                "X-Forwarded-Host": "evil.example.com",
            },
        )
        assert res.status_code == 403
        assert res.json()["detail"]["code"] == "CSRF_REJECTED"


def test_change_password_is_ip_rate_limited(tmp_path: Path) -> None:
    from tests.auth_helpers import authenticate_test_app

    cfg = _make_settings(tmp_path).model_copy(update={"auth_ip_rate_limit_max": 2})
    app = authenticate_test_app(
        create_app(
            settings=cfg,
            auth_store=LocalFileAuthStore(tmp_path / "auth", prefix="test"),
        )
    )
    payload = {"current_password": "WrongPassword123", "new_password": "AnotherStrong123"}
    with TestClient(app) as client:
        for _ in range(2):
            res = client.post("/api/v1/auth/change-password", json=payload)
            assert res.status_code == 400
            assert res.json()["detail"]["code"] == "INVALID_CURRENT_PASSWORD"
        limited = client.post("/api/v1/auth/change-password", json=payload)
        assert limited.status_code == 429
        assert limited.json()["detail"]["code"] == "RATE_LIMITED"
        assert limited.headers["Cache-Control"] == "no-store"
        assert int(limited.headers["Retry-After"]) >= 1


@pytest.mark.parametrize("opaque_origin", ["null", "data:", "file://", "not-a-url"])
def test_is_origin_allowed_rejects_opaque_origin_even_without_referer(opaque_origin: str) -> None:
    from app.auth.security import is_origin_allowed

    assert (
        is_origin_allowed(
            origin=opaque_origin,
            referer=None,
            allowed_origins={"https://app.fractanomics.test"},
            request_host="api.fractanomics.test",
        )
        is False
    )
    # A same-origin Referer must not rescue a present-but-opaque Origin header.
    assert (
        is_origin_allowed(
            origin=opaque_origin,
            referer="https://app.fractanomics.test/login",
            allowed_origins={"https://app.fractanomics.test"},
            request_host="api.fractanomics.test",
        )
        is False
    )


def test_is_origin_allowed_keeps_absent_origin_and_allowed_origin_behaviour() -> None:
    from app.auth.security import is_origin_allowed

    allowed = {"https://app.fractanomics.test"}
    assert is_origin_allowed(
        origin=None, referer=None, allowed_origins=allowed, request_host="api.test"
    )
    assert is_origin_allowed(
        origin="", referer=None, allowed_origins=allowed, request_host="api.test"
    )
    assert is_origin_allowed(
        origin="https://app.fractanomics.test",
        referer=None,
        allowed_origins=allowed,
        request_host="api.test",
    )
    assert is_origin_allowed(
        origin=None,
        referer="https://app.fractanomics.test/login",
        allowed_origins=allowed,
        request_host="api.test",
    )
    assert not is_origin_allowed(
        origin=None,
        referer="https://evil.example.com/",
        allowed_origins=allowed,
        request_host="api.test",
    )


def test_login_rejects_null_origin_csrf(tmp_path: Path) -> None:
    cfg = Settings(
        _env_file=None,
        app_env="cert",
        auth_local_dir=str(tmp_path / "auth"),
        app_public_base_url="https://app.fractanomics.test",
    )
    app = create_app(settings=cfg)
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/auth/login",
            json={"username": "testuser", "password": "StrongPassword123"},
            headers={"Origin": "null"},
        )
        assert res.status_code == 403
        assert res.json()["detail"]["code"] == "CSRF_REJECTED"


_FRONT_A = "https://fractanomics-front-cert-abc123-ew.a.run.app"
_FRONT_B = "https://fractanomics-front-cert-123456789.europe-west1.run.app"
_BACK_HOST = "fractanomics-back-cert-abc123-ew.a.run.app"


def test_multi_origin_cors_allows_proxied_frontends_and_rejects_others(tmp_path: Path) -> None:
    """Nginx rewrites Host to the backend; the browser Origin must match the allowlist."""
    cfg = Settings(
        _env_file=None,
        app_env="cert",
        auth_local_dir=str(tmp_path / "auth"),
        app_public_base_url=_FRONT_A,
        cors_origins=[_FRONT_A, _FRONT_B],
    )
    app = create_app(settings=cfg)
    with TestClient(app, base_url=f"https://{_BACK_HOST}") as client:
        for origin in (_FRONT_A, _FRONT_B):
            res = client.post(
                "/api/v1/auth/login",
                json={"username": "testuser", "password": "StrongPassword123"},
                headers={"Origin": origin},
            )
            assert res.status_code != 403, origin
        evil = client.post(
            "/api/v1/auth/login",
            json={"username": "testuser", "password": "StrongPassword123"},
            headers={"Origin": "https://evil.example.com", "X-Forwarded-Host": _FRONT_A},
        )
        assert evil.status_code == 403
        assert evil.json()["detail"]["code"] == "CSRF_REJECTED"


def test_is_origin_allowed_normalizes_allowlist_entries() -> None:
    from app.auth.security import is_origin_allowed

    allowed = {"https://app.fractanomics.test/portal/", "HTTPS://Other.Fractanomics.Test", "*", ""}
    for origin in ("https://app.fractanomics.test", "https://other.fractanomics.test"):
        assert is_origin_allowed(
            origin=origin, referer=None, allowed_origins=allowed, request_host="api.test"
        )
    assert not is_origin_allowed(
        origin="https://evil.example.com",
        referer=None,
        allowed_origins=allowed,
        request_host="api.test",
    )
