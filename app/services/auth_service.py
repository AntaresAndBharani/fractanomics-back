from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.auth.security import (
    PasswordPolicyError,
    generate_opaque_token,
    hash_password,
    hash_token,
    normalize_email,
    normalize_username,
    validate_password_policy,
    verify_dummy_password,
    verify_password,
)
from app.storage.auth_store import (
    AuthConflictError,
    AuthStore,
    SessionRecord,
    UserRecord,
)

logger = logging.getLogger(__name__)

_MAX_CAS_RETRIES = 4


class InvalidCredentialsError(Exception):
    """Raised when login credentials or current password do not match."""


class AccountLockedError(Exception):
    """Raised when an account is temporarily locked after repeated failures."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("Too many failed sign-in attempts. Please try again later.")
        self.retry_after_seconds = max(1, retry_after_seconds)


class UserAlreadyExistsError(Exception):
    """Raised when attempting to seed a user with an existing username or email."""


class UserNotFoundError(Exception):
    """Raised when an operator targets a nonexistent user account."""


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    user_id: str
    username: str
    email: str
    session_expires_at: datetime
    remember_me: bool


@dataclass(frozen=True, slots=True)
class LoginResult:
    user: AuthenticatedUser
    raw_token: str
    max_age_seconds: int


class AuthService:
    """High-level authentication, session, lockout, and CLI password management service."""

    def __init__(
        self,
        *,
        store: AuthStore,
        session_ttl_seconds: int = 86_400,
        remember_ttl_seconds: int = 2_592_000,
        max_failed_attempts: int = 5,
        lockout_seconds: int = 900,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._session_ttl_seconds = max(60, session_ttl_seconds)
        self._remember_ttl_seconds = max(self._session_ttl_seconds, remember_ttl_seconds)
        self._max_failed_attempts = max(1, max_failed_attempts)
        self._lockout_seconds = max(60, lockout_seconds)
        self._clock = clock or (lambda: datetime.now(UTC))

    def _now(self) -> datetime:
        now = self._clock()
        return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)

    async def _lookup_user_id(self, identifier: str) -> str | None:
        cleaned = identifier.strip().lower()
        if not cleaned:
            return None
        if "@" in cleaned:
            return await self._store.get_user_id_by_email(cleaned)
        return await self._store.get_user_id_by_username(cleaned)

    async def authenticate(
        self,
        *,
        username: str,
        password: str,
        remember_me: bool,
    ) -> LoginResult:
        user_id = await self._lookup_user_id(username)
        if user_id is None:
            verify_dummy_password(password)
            raise InvalidCredentialsError("Invalid username or password.")

        now = self._now()
        loaded = await self._store.get_user_by_id(user_id)
        if loaded is None:
            verify_dummy_password(password)
            raise InvalidCredentialsError("Invalid username or password.")

        user = loaded.record
        if user.locked_until is not None and user.locked_until > now:
            retry_after = int((user.locked_until - now).total_seconds()) + 1
            verify_dummy_password(password)
            raise AccountLockedError(retry_after_seconds=retry_after)

        valid, needs_rehash = verify_password(user.password_hash, password)
        if not valid:
            await self._record_failed_attempt(user_id)
            raise InvalidCredentialsError("Invalid username or password.")

        updated_user = await self._record_successful_login(
            user_id=user_id,
            new_password_hash=hash_password(password) if needs_rehash else None,
        )
        raw_token, ttl, expires_at = await self._create_session(
            user=updated_user, remember_me=remember_me, now=now
        )
        return LoginResult(
            user=AuthenticatedUser(
                user_id=updated_user.user_id,
                username=updated_user.display_username,
                email=updated_user.email,
                session_expires_at=expires_at,
                remember_me=remember_me,
            ),
            raw_token=raw_token,
            max_age_seconds=ttl,
        )

    async def _record_failed_attempt(self, user_id: str) -> None:
        for _ in range(_MAX_CAS_RETRIES):
            loaded = await self._store.get_user_by_id(user_id)
            if loaded is None:
                return
            now = self._now()
            user = loaded.record
            # Reset counter after a previous lockout has expired.
            base_attempts = (
                0
                if (user.locked_until is not None and user.locked_until <= now)
                else user.failed_login_attempts
            )
            attempts = base_attempts + 1
            locked_until: datetime | None = user.locked_until
            if attempts >= self._max_failed_attempts:
                locked_until = now + timedelta(seconds=self._lockout_seconds)
            elif user.locked_until is not None and user.locked_until <= now:
                locked_until = None
            updated = user.model_copy(
                update={
                    "failed_login_attempts": attempts,
                    "locked_until": locked_until,
                    "updated_at": now,
                }
            )
            try:
                await self._store.save_user(updated, expected_version=loaded.version)
                return
            except AuthConflictError:
                continue

    async def _record_successful_login(
        self,
        *,
        user_id: str,
        new_password_hash: str | None,
    ) -> UserRecord:
        for _ in range(_MAX_CAS_RETRIES):
            loaded = await self._store.get_user_by_id(user_id)
            if loaded is None:
                raise InvalidCredentialsError("Invalid username or password.")
            user = loaded.record
            if (
                user.failed_login_attempts == 0
                and user.locked_until is None
                and new_password_hash is None
            ):
                return user
            now = self._now()
            updates: dict[str, object] = {
                "failed_login_attempts": 0,
                "locked_until": None,
                "updated_at": now,
            }
            if new_password_hash is not None:
                updates["password_hash"] = new_password_hash
            updated = user.model_copy(update=updates)
            try:
                saved = await self._store.save_user(updated, expected_version=loaded.version)
                return saved.record
            except AuthConflictError:
                continue
        raise AuthConflictError("Concurrent update while recording login.")

    async def _create_session(
        self,
        *,
        user: UserRecord,
        remember_me: bool,
        now: datetime,
    ) -> tuple[str, int, datetime]:
        raw_token = generate_opaque_token()
        ttl = self._remember_ttl_seconds if remember_me else self._session_ttl_seconds
        expires_at = now + timedelta(seconds=ttl)
        session = SessionRecord(
            token_hash=hash_token(raw_token),
            user_id=user.user_id,
            session_version=user.session_version,
            remember_me=remember_me,
            created_at=now,
            expires_at=expires_at,
        )
        await self._store.save_session(session)
        return raw_token, ttl, expires_at

    async def get_authenticated_user(self, raw_token: str | None) -> AuthenticatedUser | None:
        if not raw_token or len(raw_token) < 16:
            return None
        token_hash = hash_token(raw_token)
        session_loaded = await self._store.get_session(token_hash)
        if session_loaded is None:
            return None
        session = session_loaded.record
        now = self._now()
        if session.expires_at <= now:
            await self._store.delete_session(token_hash)
            return None
        user_loaded = await self._store.get_user_by_id(session.user_id)
        if user_loaded is None:
            return None
        user = user_loaded.record
        if session.session_version != user.session_version:
            return None
        return AuthenticatedUser(
            user_id=user.user_id,
            username=user.display_username,
            email=user.email,
            session_expires_at=session.expires_at,
            remember_me=session.remember_me,
        )

    async def logout(self, raw_token: str | None) -> None:
        if not raw_token or len(raw_token) < 16:
            return
        await self._store.delete_session(hash_token(raw_token))

    async def logout_all(self, user_id: str) -> None:
        for _ in range(_MAX_CAS_RETRIES):
            loaded = await self._store.get_user_by_id(user_id)
            if loaded is None:
                return
            updated = loaded.record.model_copy(
                update={
                    "session_version": loaded.record.session_version + 1,
                    "updated_at": self._now(),
                }
            )
            try:
                await self._store.save_user(updated, expected_version=loaded.version)
                return
            except AuthConflictError:
                continue
        raise AuthConflictError("Failed to revoke sessions due to concurrent updates.")

    async def change_password(
        self,
        *,
        user_id: str,
        current_password: str,
        new_password: str,
        current_raw_token: str | None,
        remember_me: bool,
    ) -> LoginResult:
        validate_password_policy(new_password)
        loaded = await self._store.get_user_by_id(user_id)
        if loaded is None:
            raise InvalidCredentialsError("Account not found.")
        valid, _ = verify_password(loaded.record.password_hash, current_password)
        if not valid:
            raise InvalidCredentialsError("Current password is incorrect.")
        if current_password == new_password:
            raise PasswordPolicyError("New password must be different from your current password.")

        now = self._now()
        new_hash = hash_password(new_password)
        updated_user: UserRecord | None = None
        for _ in range(_MAX_CAS_RETRIES):
            current = await self._store.get_user_by_id(user_id)
            if current is None:
                raise InvalidCredentialsError("Account not found.")
            candidate = current.record.model_copy(
                update={
                    "password_hash": new_hash,
                    "failed_login_attempts": 0,
                    "locked_until": None,
                    "session_version": current.record.session_version + 1,
                    "updated_at": now,
                }
            )
            try:
                saved = await self._store.save_user(candidate, expected_version=current.version)
                updated_user = saved.record
                break
            except AuthConflictError:
                continue
        if updated_user is None:
            raise AuthConflictError("Concurrent update while changing password.")

        if current_raw_token:
            await self._store.delete_session(hash_token(current_raw_token))

        raw_token, ttl, expires_at = await self._create_session(
            user=updated_user, remember_me=remember_me, now=now
        )
        return LoginResult(
            user=AuthenticatedUser(
                user_id=updated_user.user_id,
                username=updated_user.display_username,
                email=updated_user.email,
                session_expires_at=expires_at,
                remember_me=remember_me,
            ),
            raw_token=raw_token,
            max_age_seconds=ttl,
        )

    async def set_password(self, *, identifier: str, new_password: str) -> UserRecord:
        """Operator CLI helper: set a user's password, unlock account, and revoke all sessions."""
        validate_password_policy(new_password)
        user_id = await self._lookup_user_id(identifier)
        if user_id is None:
            raise UserNotFoundError(f"User '{identifier.strip()}' not found.")

        now = self._now()
        new_hash = hash_password(new_password)
        for _ in range(_MAX_CAS_RETRIES):
            loaded = await self._store.get_user_by_id(user_id)
            if loaded is None:
                raise UserNotFoundError(f"User '{identifier.strip()}' not found.")
            updated = loaded.record.model_copy(
                update={
                    "password_hash": new_hash,
                    "session_version": loaded.record.session_version + 1,
                    "failed_login_attempts": 0,
                    "locked_until": None,
                    "updated_at": now,
                }
            )
            try:
                saved = await self._store.save_user(updated, expected_version=loaded.version)
                return saved.record
            except AuthConflictError:
                continue
        raise AuthConflictError("Concurrent update while setting password.")

    async def seed_user(
        self, *, username: str, email: str, password: str | None = None
    ) -> UserRecord:
        """Create an account idempotently with an optional initial password."""
        display_username = username.strip()
        canonical_username = normalize_username(display_username)
        canonical_email = normalize_email(email)
        if password is not None:
            validate_password_policy(password)

        existing_by_user = await self._store.get_user_id_by_username(canonical_username)
        if existing_by_user is not None:
            loaded = await self._store.get_user_by_id(existing_by_user)
            if loaded is not None:
                if password is not None:
                    return await self.set_password(
                        identifier=canonical_username, new_password=password
                    )
                return loaded.record

        existing_by_email = await self._store.get_user_id_by_email(canonical_email)
        if existing_by_email is not None:
            raise UserAlreadyExistsError(
                f"Email '{canonical_email}' is already linked to another user."
            )

        now = self._now()
        user_id = f"usr_{uuid.uuid4().hex}"
        password_hash = hash_password(
            password if password is not None else secrets.token_urlsafe(48)
        )
        user = UserRecord(
            user_id=user_id,
            username=canonical_username,
            display_username=display_username,
            email=canonical_email,
            password_hash=password_hash,
            session_version=1,
            failed_login_attempts=0,
            locked_until=None,
            created_at=now,
            updated_at=now,
        )
        await self._store.save_user(user, expected_version="0")
        await self._store.save_username_index(canonical_username, user_id)
        await self._store.save_email_index(canonical_email, user_id)
        return user
