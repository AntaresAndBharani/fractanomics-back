from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections import deque
from collections.abc import Callable
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

PASSWORD_MIN_LENGTH = 12
PASSWORD_MAX_LENGTH = 128

_USERNAME_PATTERN = re.compile(r"^[a-z0-9._-]{3,32}$")
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_HASHER = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2)
_DUMMY_HASH = _HASHER.hash(secrets.token_urlsafe(32))


class PasswordPolicyError(ValueError):
    """Raised when a candidate password violates strength requirements."""


def normalize_username(raw: str) -> str:
    cleaned = raw.strip().lower()
    if not _USERNAME_PATTERN.fullmatch(cleaned):
        raise ValueError(
            "Username must be 3-32 characters using letters, numbers, '.', '_', or '-'."
        )
    return cleaned


def normalize_email(raw: str) -> str:
    cleaned = raw.strip().lower()
    if len(cleaned) > 254 or not _EMAIL_PATTERN.fullmatch(cleaned):
        raise ValueError("Email address format is invalid.")
    return cleaned


def validate_password_policy(password: str) -> None:
    if len(password) < PASSWORD_MIN_LENGTH:
        raise PasswordPolicyError(
            f"Password must be at least {PASSWORD_MIN_LENGTH} characters long."
        )
    if len(password) > PASSWORD_MAX_LENGTH:
        raise PasswordPolicyError(
            f"Password must be at most {PASSWORD_MAX_LENGTH} characters long."
        )
    if not any(ch.islower() for ch in password):
        raise PasswordPolicyError("Password must include at least one lowercase letter.")
    if not any(ch.isupper() for ch in password):
        raise PasswordPolicyError("Password must include at least one uppercase letter.")
    if not any(ch.isdigit() for ch in password):
        raise PasswordPolicyError("Password must include at least one number.")


def hash_password(password: str) -> str:
    return _HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> tuple[bool, bool]:
    """Verify a password against an Argon2id PHC hash. Returns (valid, needs_rehash)."""
    if not password_hash or not password:
        return False, False
    try:
        valid = _HASHER.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False, False
    if not valid:
        return False, False
    return True, _HASHER.check_needs_rehash(password_hash)


def verify_dummy_password(password: str) -> None:
    """Perform a dummy Argon2 verification to equalize timing when a user does not exist."""
    try:
        _HASHER.verify(_DUMMY_HASH, password or "invalid")
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        pass


def generate_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def account_portfolio_key_hash(user_id: str) -> str:
    """Derive a deterministic GCS portfolio key hash bound to an authenticated account ID."""
    return hashlib.sha256(f"account:{user_id}".encode()).hexdigest()


def extract_origin(value: str | None) -> str | None:
    if not value:
        return None
    parts = urlsplit(value.strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def is_origin_allowed(
    *,
    origin: str | None,
    referer: str | None,
    allowed_origins: set[str],
    request_host: str | None,
) -> bool:
    """Validate Origin/Referer against configured origins or the current request Host."""
    origin_raw = (origin or "").strip()
    if origin_raw:
        # A present-but-opaque Origin (e.g. "null" from sandboxed iframes, data: URLs, or
        # privacy redirects) must never be treated as "absent", otherwise a cross-site
        # attacker could suppress Referer and bypass the check entirely.
        candidate = extract_origin(origin_raw)
        if candidate is None:
            return False
    else:
        candidate = extract_origin(referer)
    if candidate is None:
        # Absent Origin/Referer can occur on non-browser clients; safe when combined with
        # JSON Content-Type enforcement and SameSite=Lax cookies.
        return True

    normalized_allowed = {
        normalized
        for normalized in (extract_origin(item) for item in allowed_origins if item.strip() != "*")
        if normalized is not None
    }
    if candidate in normalized_allowed:
        return True

    if request_host:
        host_lower = request_host.strip().lower()
        cand_parts = urlsplit(candidate)
        if cand_parts.netloc.lower() == host_lower:
            return True

    return False


class InMemoryRateLimiter:
    """Bounded sliding-window rate limiter for best-effort per-IP and cooldown protection."""

    def __init__(
        self,
        *,
        max_attempts: int,
        window_seconds: int,
        max_keys: int = 2048,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_attempts = max(1, max_attempts)
        self._window_seconds = max(1, window_seconds)
        self._max_keys = max(16, max_keys)
        self._clock = clock or time.monotonic
        self._hits: dict[str, deque[float]] = {}

    def _prune_key(self, key: str, now: float) -> deque[float] | None:
        bucket = self._hits.get(key)
        if bucket is None:
            return None
        cutoff = now - self._window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            self._hits.pop(key, None)
            return None
        return bucket

    def _evict_if_full(self, now: float) -> None:
        if len(self._hits) < self._max_keys:
            return
        stale_keys = [k for k in list(self._hits) if self._prune_key(k, now) is None]
        if stale_keys:
            return
        while len(self._hits) >= self._max_keys:
            oldest_key = next(iter(self._hits))
            self._hits.pop(oldest_key, None)

    def check_and_record(self, key: str) -> int | None:
        """Record an attempt. Returns retry_after_seconds if rate-limited, else None."""
        now = self._clock()
        bucket = self._prune_key(key, now)
        if bucket is not None and len(bucket) >= self._max_attempts:
            retry_after = max(1, int(self._window_seconds - (now - bucket[0])) + 1)
            return retry_after
        if bucket is None:
            self._evict_if_full(now)
            bucket = deque()
            self._hits[key] = bucket
        bucket.append(now)
        return None
