from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.config import Settings
from app.storage.gcs_auth import DEFAULT_METADATA_TOKEN_URL, GcsTokenError, GcsTokenProvider

logger = logging.getLogger(__name__)

_DEFAULT_STORAGE_BASE_URL = "https://storage.googleapis.com"
_T = TypeVar("_T", bound=BaseModel)


class AuthStoreError(Exception):
    """Raised when auth persistence is unavailable or returns an unexpected error."""


class AuthConflictError(AuthStoreError):
    """Raised when a CAS write loses a race against a concurrent update."""


class UserRecord(BaseModel):
    """Canonical persisted user account record."""

    model_config = ConfigDict(extra="ignore")

    user_id: str = Field(min_length=1, max_length=128)
    username: str = Field(min_length=3, max_length=32)
    display_username: str = Field(min_length=3, max_length=32)
    email: str = Field(min_length=3, max_length=254)
    password_hash: str = Field(min_length=1, max_length=512)
    session_version: int = Field(default=1, ge=1)
    failed_login_attempts: int = Field(default=0, ge=0)
    locked_until: datetime | None = None
    reset_requests: list[datetime] = Field(default_factory=list)
    active_reset_token_hash: str | None = None
    created_at: datetime
    updated_at: datetime


class UserIndexRecord(BaseModel):
    """Lookup index record mapping a hashed username or email to a user_id."""

    model_config = ConfigDict(extra="ignore")

    user_id: str = Field(min_length=1, max_length=128)


class SessionRecord(BaseModel):
    """Server-side opaque session record indexed by SHA-256(raw_token)."""

    model_config = ConfigDict(extra="ignore")

    token_hash: str = Field(min_length=64, max_length=64)
    user_id: str = Field(min_length=1, max_length=128)
    session_version: int = Field(ge=1)
    remember_me: bool = False
    created_at: datetime
    expires_at: datetime


class ResetTokenRecord(BaseModel):
    """Single-use password reset token record indexed by SHA-256(raw_token)."""

    model_config = ConfigDict(extra="ignore")

    token_hash: str = Field(min_length=64, max_length=64)
    user_id: str = Field(min_length=1, max_length=128)
    created_at: datetime
    expires_at: datetime
    consumed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class VersionedRecord[T: BaseModel]:
    record: T
    version: str


def _normalize_prefix(prefix: str) -> str:
    return prefix.strip().strip("/")


def _is_ascii_digits(value: str) -> bool:
    return bool(value) and value.isascii() and value.isdigit()


def _hash_lookup_key(value: str) -> str:
    return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()


def _auth_key(prefix: str, relative: str) -> str:
    clean_prefix = _normalize_prefix(prefix)
    rel = relative.strip("/")
    return f"{clean_prefix}/auth/{rel}" if clean_prefix else f"auth/{rel}"


def _user_key(prefix: str, user_id: str) -> str:
    return _auth_key(prefix, f"users/by-id/{user_id.strip()}.json")


def _username_index_key(prefix: str, username: str) -> str:
    return _auth_key(prefix, f"indexes/username/{_hash_lookup_key(username)}.json")


def _email_index_key(prefix: str, email: str) -> str:
    return _auth_key(prefix, f"indexes/email/{_hash_lookup_key(email)}.json")


def _session_key(prefix: str, token_hash: str) -> str:
    return _auth_key(prefix, f"sessions/{token_hash.strip().lower()}.json")


def _reset_key(prefix: str, token_hash: str) -> str:
    return _auth_key(prefix, f"resets/{token_hash.strip().lower()}.json")


class AuthStore(Protocol):
    async def get_user_by_id(self, user_id: str) -> VersionedRecord[UserRecord] | None: ...

    async def get_user_id_by_username(self, username: str) -> str | None: ...

    async def get_user_id_by_email(self, email: str) -> str | None: ...

    async def save_user(
        self,
        user: UserRecord,
        expected_version: str,
    ) -> VersionedRecord[UserRecord]: ...

    async def save_username_index(self, username: str, user_id: str) -> None: ...

    async def save_email_index(self, email: str, user_id: str) -> None: ...

    async def get_session(self, token_hash: str) -> VersionedRecord[SessionRecord] | None: ...

    async def save_session(self, session: SessionRecord) -> None: ...

    async def delete_session(self, token_hash: str) -> None: ...

    async def get_reset_token(
        self, token_hash: str
    ) -> VersionedRecord[ResetTokenRecord] | None: ...

    async def save_reset_token(
        self,
        record: ResetTokenRecord,
        expected_version: str,
    ) -> VersionedRecord[ResetTokenRecord]: ...


class NullAuthStore:
    """Fallback store that fails loudly when no auth storage is configured."""

    async def get_user_by_id(self, user_id: str) -> VersionedRecord[UserRecord] | None:
        raise AuthStoreError("Auth storage is not configured.")

    async def get_user_id_by_username(self, username: str) -> str | None:
        raise AuthStoreError("Auth storage is not configured.")

    async def get_user_id_by_email(self, email: str) -> str | None:
        raise AuthStoreError("Auth storage is not configured.")

    async def save_user(
        self, user: UserRecord, expected_version: str
    ) -> VersionedRecord[UserRecord]:
        raise AuthStoreError("Auth storage is not configured.")

    async def save_username_index(self, username: str, user_id: str) -> None:
        raise AuthStoreError("Auth storage is not configured.")

    async def save_email_index(self, email: str, user_id: str) -> None:
        raise AuthStoreError("Auth storage is not configured.")

    async def get_session(self, token_hash: str) -> VersionedRecord[SessionRecord] | None:
        raise AuthStoreError("Auth storage is not configured.")

    async def save_session(self, session: SessionRecord) -> None:
        raise AuthStoreError("Auth storage is not configured.")

    async def delete_session(self, token_hash: str) -> None:
        raise AuthStoreError("Auth storage is not configured.")

    async def get_reset_token(self, token_hash: str) -> VersionedRecord[ResetTokenRecord] | None:
        raise AuthStoreError("Auth storage is not configured.")

    async def save_reset_token(
        self, record: ResetTokenRecord, expected_version: str
    ) -> VersionedRecord[ResetTokenRecord]:
        raise AuthStoreError("Auth storage is not configured.")


class LocalFileAuthStore:
    """Filesystem-backed CAS auth store for local development and tests."""

    def __init__(self, base_dir: str | Path, prefix: str = "local") -> None:
        self._base_dir = Path(base_dir)
        self._prefix = prefix
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _path_for(self, object_key: str) -> Path:
        return self._base_dir / object_key

    def _read_envelope(self, path: Path, model: type[_T]) -> VersionedRecord[_T] | None:
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AuthStoreError(f"Failed reading local auth record: {exc}") from exc
        if not isinstance(raw, dict):
            raise AuthStoreError("Corrupted local auth record envelope.")
        version = str(raw.get("version", "")).strip()
        if not _is_ascii_digits(version):
            raise AuthStoreError("Local auth record missing numeric version.")
        data = raw.get("data")
        try:
            parsed = model.model_validate(data)
        except ValueError as exc:
            raise AuthStoreError(f"Invalid local auth record payload: {exc}") from exc
        return VersionedRecord(record=parsed, version=version)

    def _write_envelope(
        self,
        path: Path,
        record: _T,
        expected_version: str | None,
    ) -> VersionedRecord[_T]:
        existing_version: str | None = None
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
                existing_version = str(existing.get("version", "")).strip()
            except (OSError, ValueError) as exc:
                raise AuthStoreError(f"Failed reading existing local auth record: {exc}") from exc

        if expected_version is not None:
            if not _is_ascii_digits(expected_version):
                raise AuthStoreError("Expected version must be a numeric string.")
            if expected_version == "0":
                if existing_version is not None:
                    raise AuthConflictError("Auth record already exists.")
                next_version = "1"
            else:
                if existing_version != expected_version:
                    raise AuthConflictError("Auth record version conflict.")
                next_version = str(int(existing_version) + 1)
        else:
            next_version = (
                str(int(existing_version) + 1)
                if existing_version is not None and _is_ascii_digits(existing_version)
                else "1"
            )

        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "version": next_version,
                "data": record.model_dump(mode="json"),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            os.replace(tmp_name, path)
        except OSError as exc:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise AuthStoreError(f"Failed writing local auth record: {exc}") from exc
        return VersionedRecord(record=record, version=next_version)

    async def _load(self, object_key: str, model: type[_T]) -> VersionedRecord[_T] | None:
        path = self._path_for(object_key)
        async with self._lock_for(object_key):
            return await asyncio.to_thread(self._read_envelope, path, model)

    async def _save(
        self,
        object_key: str,
        record: _T,
        expected_version: str | None,
    ) -> VersionedRecord[_T]:
        path = self._path_for(object_key)
        async with self._lock_for(object_key):
            return await asyncio.to_thread(self._write_envelope, path, record, expected_version)

    async def _delete(self, object_key: str) -> None:
        path = self._path_for(object_key)
        async with self._lock_for(object_key):
            try:
                await asyncio.to_thread(path.unlink, missing_ok=True)
            except OSError as exc:
                raise AuthStoreError(f"Failed deleting local auth record: {exc}") from exc

    async def get_user_by_id(self, user_id: str) -> VersionedRecord[UserRecord] | None:
        return await self._load(_user_key(self._prefix, user_id), UserRecord)

    async def get_user_id_by_username(self, username: str) -> str | None:
        res = await self._load(_username_index_key(self._prefix, username), UserIndexRecord)
        return res.record.user_id if res else None

    async def get_user_id_by_email(self, email: str) -> str | None:
        res = await self._load(_email_index_key(self._prefix, email), UserIndexRecord)
        return res.record.user_id if res else None

    async def save_user(
        self, user: UserRecord, expected_version: str
    ) -> VersionedRecord[UserRecord]:
        return await self._save(_user_key(self._prefix, user.user_id), user, expected_version)

    async def save_username_index(self, username: str, user_id: str) -> None:
        await self._save(
            _username_index_key(self._prefix, username),
            UserIndexRecord(user_id=user_id),
            expected_version="0",
        )

    async def save_email_index(self, email: str, user_id: str) -> None:
        await self._save(
            _email_index_key(self._prefix, email),
            UserIndexRecord(user_id=user_id),
            expected_version="0",
        )

    async def get_session(self, token_hash: str) -> VersionedRecord[SessionRecord] | None:
        return await self._load(_session_key(self._prefix, token_hash), SessionRecord)

    async def save_session(self, session: SessionRecord) -> None:
        await self._save(
            _session_key(self._prefix, session.token_hash), session, expected_version="0"
        )

    async def delete_session(self, token_hash: str) -> None:
        await self._delete(_session_key(self._prefix, token_hash))

    async def get_reset_token(self, token_hash: str) -> VersionedRecord[ResetTokenRecord] | None:
        return await self._load(_reset_key(self._prefix, token_hash), ResetTokenRecord)

    async def save_reset_token(
        self, record: ResetTokenRecord, expected_version: str
    ) -> VersionedRecord[ResetTokenRecord]:
        return await self._save(
            _reset_key(self._prefix, record.token_hash), record, expected_version
        )


class GcsAuthStore:
    """Async zero-dependency GCS JSON API v1 auth store using ifGenerationMatch CAS."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        bucket: str,
        prefix: str = "cert",
        access_token: str = "",
        metadata_token_url: str = DEFAULT_METADATA_TOKEN_URL,
        storage_base_url: str = _DEFAULT_STORAGE_BASE_URL,
        clock: Callable[[], float] | None = None,
        token_provider: GcsTokenProvider | None = None,
    ) -> None:
        clean_bucket = bucket.strip()
        if not clean_bucket:
            raise ValueError("GCS auth bucket name must not be empty")
        self._client = client
        self._bucket = clean_bucket
        self._prefix = prefix
        self._storage_base_url = storage_base_url.rstrip("/")
        self._token_provider = token_provider or GcsTokenProvider(
            client=client,
            access_token=access_token,
            metadata_token_url=metadata_token_url,
            clock=clock,
        )

    async def _get_access_token(self, *, force_refresh: bool = False) -> str:
        try:
            return await self._token_provider.get_access_token(force_refresh=force_refresh)
        except GcsTokenError as exc:
            raise AuthStoreError(str(exc)) from exc

    def _download_url(self, object_key: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(object_key, safe="")
        return f"{self._storage_base_url}/download/storage/v1/b/{bucket_enc}/o/{obj_enc}?alt=media"

    def _upload_url(self, object_key: str, expected_version: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(object_key, safe="")
        gen_enc = quote(expected_version, safe="")
        return (
            f"{self._storage_base_url}/upload/storage/v1/b/{bucket_enc}/o"
            f"?uploadType=media&name={obj_enc}&ifGenerationMatch={gen_enc}"
        )

    def _delete_url(self, object_key: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(object_key, safe="")
        return f"{self._storage_base_url}/storage/v1/b/{bucket_enc}/o/{obj_enc}"

    async def _load(self, object_key: str, model: type[_T]) -> VersionedRecord[_T] | None:
        url = self._download_url(object_key)
        token = await self._get_access_token()
        try:
            response = await self._client.get(url, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise AuthStoreError(f"GCS auth read failed: {exc}") from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            try:
                response = await self._client.get(url, headers={"Authorization": f"Bearer {token}"})
            except httpx.HTTPError as exc:
                raise AuthStoreError(f"GCS auth read retry failed: {exc}") from exc

        if response.status_code == 404:
            snippet = response.text.strip().replace("\n", " ")[:240]
            lowered = snippet.lower()
            if "<html" in lowered or ("bucket" in lowered and "no such object" not in lowered):
                raise AuthStoreError(f"GCS returned HTTP 404 loading auth object: {snippet}")
            return None

        if response.status_code != 200:
            raise AuthStoreError(f"GCS returned HTTP {response.status_code} loading auth object.")

        generation = response.headers.get("x-goog-generation", "").strip()
        if not _is_ascii_digits(generation):
            raise AuthStoreError("GCS auth download missing valid x-goog-generation header.")

        try:
            parsed = model.model_validate_json(response.content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AuthStoreError(f"Failed parsing GCS auth record JSON: {exc}") from exc
        return VersionedRecord(record=parsed, version=generation)

    async def _save(
        self,
        object_key: str,
        record: _T,
        expected_version: str,
    ) -> VersionedRecord[_T]:
        if not _is_ascii_digits(expected_version):
            raise AuthStoreError("Expected GCS generation must be a numeric string.")
        url = self._upload_url(object_key, expected_version)
        payload_bytes = record.model_dump_json().encode("utf-8")
        token = await self._get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            response = await self._client.post(url, content=payload_bytes, headers=headers)
        except httpx.HTTPError as exc:
            raise AuthStoreError(f"GCS auth write failed: {exc}") from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            try:
                response = await self._client.post(url, content=payload_bytes, headers=headers)
            except httpx.HTTPError as exc:
                raise AuthStoreError(f"GCS auth write retry failed: {exc}") from exc

        if response.status_code == 412:
            raise AuthConflictError("GCS auth record version conflict.")
        if response.status_code not in (200, 201):
            raise AuthStoreError(f"GCS returned HTTP {response.status_code} saving auth object.")

        try:
            meta: object = response.json()
        except ValueError as exc:
            raise AuthStoreError("GCS auth upload response did not return JSON metadata.") from exc
        if not isinstance(meta, dict):
            raise AuthStoreError("Unexpected GCS auth upload metadata shape.")
        generation = str(meta.get("generation", "")).strip()
        if not _is_ascii_digits(generation):
            raise AuthStoreError("GCS auth upload metadata missing numeric generation.")
        return VersionedRecord(record=record, version=generation)

    async def _delete(self, object_key: str) -> None:
        url = self._delete_url(object_key)
        token = await self._get_access_token()
        try:
            response = await self._client.delete(url, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise AuthStoreError(f"GCS auth delete failed: {exc}") from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            try:
                response = await self._client.delete(
                    url, headers={"Authorization": f"Bearer {token}"}
                )
            except httpx.HTTPError as exc:
                raise AuthStoreError(f"GCS auth delete retry failed: {exc}") from exc

        if response.status_code not in (200, 204, 404):
            raise AuthStoreError(f"GCS returned HTTP {response.status_code} deleting auth object.")

    async def get_user_by_id(self, user_id: str) -> VersionedRecord[UserRecord] | None:
        return await self._load(_user_key(self._prefix, user_id), UserRecord)

    async def get_user_id_by_username(self, username: str) -> str | None:
        res = await self._load(_username_index_key(self._prefix, username), UserIndexRecord)
        return res.record.user_id if res else None

    async def get_user_id_by_email(self, email: str) -> str | None:
        res = await self._load(_email_index_key(self._prefix, email), UserIndexRecord)
        return res.record.user_id if res else None

    async def save_user(
        self, user: UserRecord, expected_version: str
    ) -> VersionedRecord[UserRecord]:
        return await self._save(_user_key(self._prefix, user.user_id), user, expected_version)

    async def save_username_index(self, username: str, user_id: str) -> None:
        await self._save(
            _username_index_key(self._prefix, username),
            UserIndexRecord(user_id=user_id),
            expected_version="0",
        )

    async def save_email_index(self, email: str, user_id: str) -> None:
        await self._save(
            _email_index_key(self._prefix, email),
            UserIndexRecord(user_id=user_id),
            expected_version="0",
        )

    async def get_session(self, token_hash: str) -> VersionedRecord[SessionRecord] | None:
        return await self._load(_session_key(self._prefix, token_hash), SessionRecord)

    async def save_session(self, session: SessionRecord) -> None:
        await self._save(
            _session_key(self._prefix, session.token_hash), session, expected_version="0"
        )

    async def delete_session(self, token_hash: str) -> None:
        await self._delete(_session_key(self._prefix, token_hash))

    async def get_reset_token(self, token_hash: str) -> VersionedRecord[ResetTokenRecord] | None:
        return await self._load(_reset_key(self._prefix, token_hash), ResetTokenRecord)

    async def save_reset_token(
        self, record: ResetTokenRecord, expected_version: str
    ) -> VersionedRecord[ResetTokenRecord]:
        return await self._save(
            _reset_key(self._prefix, record.token_hash), record, expected_version
        )


def build_auth_store(
    settings: Settings,
    client: httpx.AsyncClient,
    token_provider: GcsTokenProvider | None = None,
) -> AuthStore:
    """Build the configured dedicated AuthStore (never falls back to HISTORY_GCS_BUCKET)."""
    bucket = settings.auth_gcs_bucket.strip()
    prefix = settings.effective_auth_gcs_prefix
    if bucket:
        return GcsAuthStore(
            client=client,
            bucket=bucket,
            prefix=prefix,
            access_token=settings.gcs_access_token,
            token_provider=token_provider,
        )
    local_dir = settings.auth_local_dir.strip()
    if local_dir:
        return LocalFileAuthStore(base_dir=local_dir, prefix=prefix)
    return NullAuthStore()
