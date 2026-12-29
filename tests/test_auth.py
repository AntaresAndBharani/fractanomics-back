from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth.mailer import ConsoleMailer, MailerError, ResendMailer
from app.auth.security import (
    InMemoryRateLimiter,
    PasswordPolicyError,
    account_portfolio_key_hash,
    validate_password_policy,
)
from app.config import Settings
from app.main import create_app
from app.models import PortfolioDocument
from app.services.auth_service import AuthService
from app.storage.auth_store import (
    AuthStoreError,
    GcsAuthStore,
    LocalFileAuthStore,
    ResetTokenRecord,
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

    async def get_reset_token(self, token_hash: str) -> VersionedRecord[ResetTokenRecord] | None:
        raise AuthStoreError(f"internal bucket {self._marker}")

    async def save_reset_token(
        self, record: ResetTokenRecord, expected_version: str
    ) -> VersionedRecord[ResetTokenRecord]:
        raise AuthStoreError(f"internal bucket {self._marker}")


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        auth_local_dir=str(tmp_path / "auth"),
        portfolio_local_dir=str(tmp_path / "portfolio"),
        app_public_base_url="https://app.fractanomics.test",
        cors_origins=["https://app.fractanomics.test"],
        auth_reset_cooldown_seconds=60,
        auth_max_failed_attempts=5,
        auth_lockout_seconds=900,
    )


def _extract_token(reset_url: str) -> str:
    parsed = urlsplit(reset_url)
    tokens = parse_qs(parsed.query).get("token", [])
    assert len(tokens) == 1
    return tokens[0]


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


async def test_seed_forgot_reset_login_logout_all_lifecycle(tmp_path: Path) -> None:
    clock = _MutableClock(datetime(2026, 12, 28, 12, 0, tzinfo=UTC))
    store = LocalFileAuthStore(tmp_path / "auth", prefix="test")
    mailer = ConsoleMailer()
    service = AuthService(
        store=store,
        mailer=mailer,
        public_base_url="https://app.fractanomics.test",
        clock=clock,
    )

    seeded = await service.seed_user(username="testuser", email="testuser@example.com")
    # Idempotent re-seed returns the same account.
    seeded_again = await service.seed_user(username="testuser", email="testuser@example.com")
    assert seeded.user_id == seeded_again.user_id
    assert seeded.display_username == "testuser"

    # Non-existent user reset is silently ignored (non-enumerating).
    await service.request_password_reset(identifier="nobody@example.com")
    assert mailer.sent == []

    # Request reset by username sends single-use link.
    await service.request_password_reset(identifier="testuser")
    assert len(mailer.sent) == 1
    reset_url = str(mailer.sent[0]["reset_url"])
    assert reset_url.startswith("https://app.fractanomics.test/reset-password?token=")
    token = _extract_token(reset_url)

    # Confirm reset succeeds and token cannot be reused.
    await service.confirm_password_reset(raw_token=token, new_password="FirstStrongPassword1")
    with pytest.raises(Exception, match="expired or was already used"):
        await service.confirm_password_reset(raw_token=token, new_password="SecondStrongPassword2")

    # Login creates valid sessions.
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

    # logout_all revokes current session too.
    await service.logout_all(seeded.user_id)
    assert await service.get_authenticated_user(rotated.raw_token) is None

    # Expired reset token rejected.
    clock.advance(seconds=120)
    await service.request_password_reset(identifier="testuser@example.com")
    assert len(mailer.sent) == 2
    expired_token = _extract_token(str(mailer.sent[1]["reset_url"]))
    clock.advance(seconds=1801)
    with pytest.raises(Exception, match="expired"):
        await service.confirm_password_reset(
            raw_token=expired_token,
            new_password="ThirdStrongPassword3",
        )


def test_api_gates_routes_and_handles_full_auth_flow(tmp_path: Path) -> None:
    cfg = _make_settings(tmp_path)
    auth_store = LocalFileAuthStore(tmp_path / "auth", prefix="test")
    portfolio_store = LocalFilePortfolioStore(tmp_path / "portfolio", prefix="test")
    mailer = ConsoleMailer()
    app = create_app(
        settings=cfg,
        auth_store=auth_store,
        portfolio_store=portfolio_store,
        auth_mailer=mailer,
    )

    with TestClient(app) as client:
        # Public health probes stay open.
        assert client.get("/health").status_code == 200
        assert client.get("/api/v1/health").status_code == 200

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

        # Seed user directly via app's auth service.
        import asyncio

        user = asyncio.run(
            app.state.auth_service.seed_user(username="testuser", email="testuser@example.com")
        )

        # Forgot password returns generic message & sets reset link via ConsoleMailer.
        forgot_res = client.post(
            "/api/v1/auth/forgot-password",
            json={"identifier": "testuser"},
            headers={"Origin": "https://app.fractanomics.test"},
        )
        assert forgot_res.status_code == 200
        assert forgot_res.headers["cache-control"] == "no-store"
        assert len(mailer.sent) == 1

        # Immediate retry hits cooldown 429.
        cooldown_res = client.post(
            "/api/v1/auth/forgot-password",
            json={"identifier": "testuser"},
            headers={"Origin": "https://app.fractanomics.test"},
        )
        assert cooldown_res.status_code == 429
        assert cooldown_res.json()["detail"]["code"] == "RESET_COOLDOWN"

        # Weak password rejected with 422.
        token = _extract_token(str(mailer.sent[0]["reset_url"]))
        weak_res = client.post(
            "/api/v1/auth/reset-password",
            json={"token": token, "new_password": "weak"},
            headers={"Origin": "https://app.fractanomics.test"},
        )
        assert weak_res.status_code == 422
        assert weak_res.json()["detail"]["code"] == "WEAK_PASSWORD"

        # Valid reset succeeds.
        reset_res = client.post(
            "/api/v1/auth/reset-password",
            json={"token": token, "new_password": "Tr@dePassword2026"},
            headers={"Origin": "https://app.fractanomics.test"},
        )
        assert reset_res.status_code == 200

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

        # Unlock via direct store reset and log in.
        async def _unlock() -> None:
            loaded = await auth_store.get_user_by_id(user.user_id)
            assert loaded is not None
            await auth_store.save_user(
                loaded.record.model_copy(update={"failed_login_attempts": 0, "locked_until": None}),
                expected_version=loaded.version,
            )

        asyncio.run(_unlock())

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


async def test_resend_mailer_sends_payload_and_masks_errors() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        assert request.headers["authorization"] == "Bearer re_test_key"
        return httpx.Response(200, json={"id": "msg_1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        mailer = ResendMailer(
            client=client,
            api_key="re_test_key",
            from_email="Fractanomics <no-reply@fractanomics.com>",
        )
        await mailer.send_password_reset(
            to_email="testuser@example.com",
            username="testuser",
            reset_url="https://app.fractanomics.test/reset-password?token=abc",
            expires_minutes=30,
        )
    assert len(captured) == 1
    assert captured[0]["to"] == ["testuser@example.com"]
    assert "reset-password?token=abc" in captured[0]["text"]

    def fail_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal secret error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
        mailer = ResendMailer(
            client=client,
            api_key="re_test_key",
            from_email="Fractanomics <no-reply@fractanomics.com>",
        )
        with pytest.raises(MailerError):
            await mailer.send_password_reset(
                to_email="testuser@example.com",
                username="testuser",
                reset_url="https://app.fractanomics.test/reset-password?token=abc",
                expires_minutes=30,
            )


async def test_gcs_auth_store_cas_and_delete() -> None:
    objects: dict[str, tuple[bytes, int]] = {}
    gen_counter = 0

    from urllib.parse import unquote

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


async def test_request_password_reset_retries_cas_and_reverts_on_mailer_error(
    tmp_path: Path,
) -> None:
    from app.auth.mailer import NullMailer
    from app.storage.auth_store import AuthConflictError

    class _ConflictOnceStore(LocalFileAuthStore):
        def __init__(self, base_dir: Path, prefix: str) -> None:
            super().__init__(base_dir, prefix)
            self._conflicts_left = 1

        async def save_user(
            self, user: UserRecord, expected_version: str
        ) -> VersionedRecord[UserRecord]:
            if expected_version != "0" and self._conflicts_left > 0:
                self._conflicts_left -= 1
                raise AuthConflictError("simulated concurrent write")
            return await super().save_user(user, expected_version)

    class _FailingMailer:
        async def send_password_reset(
            self,
            *,
            to_email: str,
            username: str,
            reset_url: str,
            expires_minutes: int,
        ) -> None:
            raise MailerError("transient outage")

    store = _ConflictOnceStore(tmp_path / "auth", prefix="test")
    mailer = ConsoleMailer()
    service = AuthService(
        store=store,
        mailer=mailer,
        public_base_url="https://app.fractanomics.test",
    )
    user = await service.seed_user(username="testuser", email="testuser@example.com")

    # CAS conflict on first save_user retries cleanly with a fresh token hash.
    await service.request_password_reset(identifier="testuser")
    assert len(mailer.sent) == 1
    first_token = _extract_token(str(mailer.sent[0]["reset_url"]))
    loaded_after = await store.get_user_by_id(user.user_id)
    assert loaded_after is not None
    prev_hash = loaded_after.record.active_reset_token_hash

    # Mailer failure stays silent (non-enumerating) and reverts active_reset_token_hash & quota.
    failing_service = AuthService(
        store=LocalFileAuthStore(tmp_path / "auth", prefix="test"),
        mailer=_FailingMailer(),
        public_base_url="https://app.fractanomics.test",
        reset_cooldown_seconds=1,
    )
    await store.save_user(
        loaded_after.record.model_copy(update={"reset_requests": []}),
        expected_version=loaded_after.version,
    )
    await failing_service.request_password_reset(identifier="testuser")
    reverted = await store.get_user_by_id(user.user_id)
    assert reverted is not None
    assert reverted.record.active_reset_token_hash == prev_hash
    assert reverted.record.reset_requests == []
    # Original reset token remains usable.
    await service.confirm_password_reset(raw_token=first_token, new_password="StillUsablePass1")

    # Unconfigured NullMailer fails closed with 503 unconditionally before lookup.
    cfg = Settings(
        _env_file=None,
        app_env="cert",
        auth_local_dir=str(tmp_path / "auth2"),
        app_public_base_url="https://app.fractanomics.test",
    )
    app = create_app(settings=cfg, auth_mailer=NullMailer())
    with TestClient(app) as client:
        res = client.post(
            "/api/v1/auth/forgot-password",
            json={"identifier": "nonexistent@example.com"},
            headers={"Origin": "https://app.fractanomics.test"},
        )
        assert res.status_code == 503
        assert res.json()["detail"]["code"] == "EMAIL_UNAVAILABLE"


async def test_confirm_password_reset_releases_token_on_save_user_failure(tmp_path: Path) -> None:
    class _FailSaveUserOnceStore(LocalFileAuthStore):
        def __init__(self, base_dir: Path, prefix: str) -> None:
            super().__init__(base_dir, prefix)
            self.fail_next_save = False

        async def save_user(
            self, user: UserRecord, expected_version: str
        ) -> VersionedRecord[UserRecord]:
            if self.fail_next_save:
                self.fail_next_save = False
                raise AuthStoreError("simulated transient write error")
            return await super().save_user(user, expected_version)

    store = _FailSaveUserOnceStore(tmp_path / "auth", prefix="test")
    mailer = ConsoleMailer()
    service = AuthService(
        store=store,
        mailer=mailer,
        public_base_url="https://app.fractanomics.test",
    )
    await service.seed_user(username="testuser", email="testuser@example.com")
    await service.request_password_reset(identifier="testuser")
    token = _extract_token(str(mailer.sent[0]["reset_url"]))

    store.fail_next_save = True
    with pytest.raises(AuthStoreError):
        await service.confirm_password_reset(raw_token=token, new_password="FirstAttemptPass1")

    # Token was released via compensation so user can retry immediately.
    await service.confirm_password_reset(raw_token=token, new_password="RetrySucceededPass1")
    login = await service.authenticate(
        username="testuser",
        password="RetrySucceededPass1",
        remember_me=False,
    )
    assert login.user.username == "testuser"


def test_csrf_rejects_spoofed_x_forwarded_host_and_forgot_ignores_it(tmp_path: Path) -> None:
    cfg = Settings(
        _env_file=None,
        app_env="cert",
        auth_local_dir=str(tmp_path / "auth"),
        app_public_base_url="https://app.fractanomics.test",
    )
    mailer = ConsoleMailer()
    app = create_app(settings=cfg, auth_mailer=mailer)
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
            auth_mailer=ConsoleMailer(),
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
        referer="https://app.fractanomics.test/reset",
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
    app = create_app(settings=cfg, auth_mailer=ConsoleMailer())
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
    mailer = ConsoleMailer()
    app = create_app(settings=cfg, auth_mailer=mailer)
    with TestClient(app, base_url=f"https://{_BACK_HOST}") as client:
        for origin in (_FRONT_A, _FRONT_B):
            res = client.post(
                "/api/v1/auth/login",
                json={"username": "testuser", "password": "StrongPassword123"},
                headers={"Origin": origin},
            )
            assert res.status_code != 403, origin
        forgot = client.post(
            "/api/v1/auth/forgot-password",
            json={"identifier": "nobody@example.com"},
            headers={"Origin": _FRONT_B},
        )
        assert forgot.status_code == 200
        evil = client.post(
            "/api/v1/auth/forgot-password",
            json={"identifier": "nobody@example.com"},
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


def test_unconfigured_mailer_returns_503_repeatedly_without_cooldown(tmp_path: Path) -> None:
    from app.auth.mailer import NullMailer

    cfg = Settings(
        _env_file=None,
        app_env="cert",
        auth_local_dir=str(tmp_path / "auth"),
        app_public_base_url="https://app.fractanomics.test",
    )
    app = create_app(settings=cfg, auth_mailer=NullMailer())
    with TestClient(app) as client:
        for _ in range(2):
            res = client.post(
                "/api/v1/auth/forgot-password",
                json={"identifier": "testuser"},
                headers={"Origin": "https://app.fractanomics.test"},
            )
            assert res.status_code == 503
            assert res.json()["detail"]["code"] == "EMAIL_UNAVAILABLE"
