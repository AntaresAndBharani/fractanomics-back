from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import quote

import httpx
from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict

from app.config import Settings
from app.models import IbkrSnapshotDocument
from app.storage.gcs_auth import GcsTokenError, GcsTokenProvider

logger = logging.getLogger(__name__)

_DEFAULT_STORAGE_BASE_URL = "https://storage.googleapis.com"
_GZIP_MAGIC = b"\x1f\x8b"


class IbkrStoreError(Exception):
    """Raised when IBKR credential or snapshot storage fails."""


class IbkrEncryptionError(Exception):
    """Base error for Flex token encryption/decryption failures."""


class IbkrEncryptionNotConfiguredError(IbkrEncryptionError):
    """Raised when IBKR_ENCRYPTION_KEY is missing or invalid."""


def mask_token_tail(token: str) -> str:
    """Return a masked display hint preserving at most the last 4 characters."""
    cleaned = token.strip()
    if len(cleaned) <= 4:
        return "••••"
    return f"••••{cleaned[-4:]}"


class IbkrCrypto:
    """Fernet symmetric encryption wrapper for stored IBKR Flex tokens."""

    def __init__(self, key: str) -> None:
        raw = key.strip()
        self._fernet: Fernet | None = None
        if raw:
            try:
                self._fernet = Fernet(raw.encode("utf-8"))
            except (ValueError, TypeError) as exc:
                raise IbkrEncryptionNotConfiguredError(
                    "IBKR_ENCRYPTION_KEY is not a valid Fernet key."
                ) from exc

    @property
    def is_configured(self) -> bool:
        return self._fernet is not None

    def encrypt(self, plaintext: str) -> str:
        if self._fernet is None:
            raise IbkrEncryptionNotConfiguredError(
                "IBKR token encryption is not configured on this server."
            )
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        if self._fernet is None:
            raise IbkrEncryptionNotConfiguredError(
                "IBKR token encryption is not configured on this server."
            )
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, TypeError) as exc:
            raise IbkrEncryptionError(
                "Stored IBKR token could not be decrypted. Please reconnect your Flex token."
            ) from exc


class IbkrConnectionRecord(BaseModel):
    """Persisted per-user IBKR Flex connection metadata and encrypted token."""

    model_config = ConfigDict(extra="ignore")

    encrypted_token: str
    token_hint: str
    query_id: str
    token_expires_at: str | None = None
    created_at: datetime
    updated_at: datetime
    last_synced_at: str | None = None
    last_sync_source: Literal["flex_api", "xml_upload"] | None = None
    last_sync_error: str | None = None
    last_sync_error_code: str | None = None


def _normalize_prefix(prefix: str) -> str:
    return prefix.strip().strip("/")


def _connection_key(prefix: str, user_id: str) -> str:
    clean_prefix = _normalize_prefix(prefix)
    rel = f"ibkr/connections/{user_id.strip()}.json"
    return f"{clean_prefix}/{rel}" if clean_prefix else rel


def _snapshot_key(prefix: str, user_id: str) -> str:
    clean_prefix = _normalize_prefix(prefix)
    rel = f"ibkr/snapshots/{user_id.strip()}.json.gz"
    return f"{clean_prefix}/{rel}" if clean_prefix else rel


def _encode_gzip_json(payload: str) -> bytes:
    return gzip.compress(payload.encode("utf-8"), compresslevel=6)


def _decode_gzip_json(raw: bytes) -> str:
    data = gzip.decompress(raw) if raw.startswith(_GZIP_MAGIC) else raw
    return data.decode("utf-8")


class IbkrStore(Protocol):
    async def get_connection(self, user_id: str) -> IbkrConnectionRecord | None: ...

    async def save_connection(self, user_id: str, record: IbkrConnectionRecord) -> None: ...

    async def delete_connection(self, user_id: str) -> None: ...

    async def get_snapshot(self, user_id: str) -> IbkrSnapshotDocument | None: ...

    async def save_snapshot(self, user_id: str, snapshot: IbkrSnapshotDocument) -> None: ...

    async def delete_snapshot(self, user_id: str) -> None: ...


class NullIbkrStore:
    """Fallback store that fails loudly when no isolated IBKR storage is configured."""

    async def get_connection(self, user_id: str) -> IbkrConnectionRecord | None:
        raise IbkrStoreError("IBKR storage is not configured.")

    async def save_connection(self, user_id: str, record: IbkrConnectionRecord) -> None:
        raise IbkrStoreError("IBKR storage is not configured.")

    async def delete_connection(self, user_id: str) -> None:
        raise IbkrStoreError("IBKR storage is not configured.")

    async def get_snapshot(self, user_id: str) -> IbkrSnapshotDocument | None:
        raise IbkrStoreError("IBKR storage is not configured.")

    async def save_snapshot(self, user_id: str, snapshot: IbkrSnapshotDocument) -> None:
        raise IbkrStoreError("IBKR storage is not configured.")

    async def delete_snapshot(self, user_id: str) -> None:
        raise IbkrStoreError("IBKR storage is not configured.")


class LocalFileIbkrStore:
    """Filesystem-backed IBKR store for local development and tests."""

    def __init__(self, base_dir: str | Path, prefix: str = "local") -> None:
        self._root = Path(base_dir)
        self._prefix = prefix
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def _path_for(self, key: str) -> Path:
        return self._root / key

    def _write_atomic(self, path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    async def get_connection(self, user_id: str) -> IbkrConnectionRecord | None:
        key = _connection_key(self._prefix, user_id)
        path = self._path_for(key)
        if not path.exists():
            return None
        raw = await asyncio.to_thread(path.read_text, "utf-8")
        try:
            return IbkrConnectionRecord.model_validate_json(raw)
        except ValueError as exc:
            raise IbkrStoreError(f"Corrupt IBKR connection record: {exc}") from exc

    async def save_connection(self, user_id: str, record: IbkrConnectionRecord) -> None:
        key = _connection_key(self._prefix, user_id)
        path = self._path_for(key)
        data = record.model_dump_json(indent=2).encode("utf-8")
        async with self._lock_for(key):
            await asyncio.to_thread(self._write_atomic, path, data)

    async def delete_connection(self, user_id: str) -> None:
        key = _connection_key(self._prefix, user_id)
        path = self._path_for(key)
        async with self._lock_for(key):
            await asyncio.to_thread(path.unlink, missing_ok=True)

    async def get_snapshot(self, user_id: str) -> IbkrSnapshotDocument | None:
        key = _snapshot_key(self._prefix, user_id)
        path = self._path_for(key)
        if not path.exists():
            return None
        raw = await asyncio.to_thread(path.read_bytes)
        try:
            return IbkrSnapshotDocument.model_validate_json(_decode_gzip_json(raw))
        except (OSError, ValueError) as exc:
            raise IbkrStoreError(f"Corrupt IBKR snapshot record: {exc}") from exc

    async def save_snapshot(self, user_id: str, snapshot: IbkrSnapshotDocument) -> None:
        key = _snapshot_key(self._prefix, user_id)
        path = self._path_for(key)
        compressed = await asyncio.to_thread(_encode_gzip_json, snapshot.model_dump_json())
        async with self._lock_for(key):
            await asyncio.to_thread(self._write_atomic, path, compressed)

    async def delete_snapshot(self, user_id: str) -> None:
        key = _snapshot_key(self._prefix, user_id)
        path = self._path_for(key)
        async with self._lock_for(key):
            await asyncio.to_thread(path.unlink, missing_ok=True)


class GcsIbkrStore:
    """GCS JSON API v1 store targeting the private AUTH_GCS_BUCKET."""

    def __init__(
        self,
        *,
        bucket: str,
        prefix: str,
        http_client: httpx.AsyncClient,
        token_provider: GcsTokenProvider,
        storage_base_url: str = _DEFAULT_STORAGE_BASE_URL,
    ) -> None:
        self._bucket = bucket.strip()
        self._prefix = prefix
        self._client = http_client
        self._token_provider = token_provider
        self._base_url = storage_base_url.rstrip("/")

    async def _auth_headers(self, *, force_refresh: bool = False) -> dict[str, str]:
        try:
            token = await self._token_provider.get_access_token(force_refresh=force_refresh)
        except GcsTokenError as exc:
            raise IbkrStoreError(f"GCS token acquisition failed: {exc}") from exc
        return {"Authorization": f"Bearer {token}"}

    async def _download(self, object_key: str) -> bytes | None:
        encoded = quote(object_key, safe="")
        url = f"{self._base_url}/storage/v1/b/{quote(self._bucket, safe='')}/o/{encoded}?alt=media"
        headers = await self._auth_headers()
        response = await self._client.get(url, headers=headers, timeout=15.0)
        if response.status_code == 401 and not self._token_provider.has_static_token:
            headers = await self._auth_headers(force_refresh=True)
            response = await self._client.get(url, headers=headers, timeout=15.0)
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise IbkrStoreError(f"GCS GET failed ({response.status_code}) for {object_key}")
        return response.content

    async def _upload(self, object_key: str, content: bytes, content_type: str) -> None:
        url = (
            f"{self._base_url}/upload/storage/v1/b/{quote(self._bucket, safe='')}/o"
            f"?uploadType=media&name={quote(object_key, safe='')}"
        )
        headers = await self._auth_headers()
        headers["Content-Type"] = content_type
        response = await self._client.post(url, headers=headers, content=content, timeout=20.0)
        if response.status_code == 401 and not self._token_provider.has_static_token:
            headers = await self._auth_headers(force_refresh=True)
            headers["Content-Type"] = content_type
            response = await self._client.post(url, headers=headers, content=content, timeout=20.0)
        if response.status_code >= 400:
            raise IbkrStoreError(f"GCS POST failed ({response.status_code}) for {object_key}")

    async def _delete(self, object_key: str) -> None:
        encoded = quote(object_key, safe="")
        url = f"{self._base_url}/storage/v1/b/{quote(self._bucket, safe='')}/o/{encoded}"
        headers = await self._auth_headers()
        response = await self._client.delete(url, headers=headers, timeout=15.0)
        if response.status_code == 401 and not self._token_provider.has_static_token:
            headers = await self._auth_headers(force_refresh=True)
            response = await self._client.delete(url, headers=headers, timeout=15.0)
        if response.status_code not in {200, 204, 404}:
            raise IbkrStoreError(f"GCS DELETE failed ({response.status_code}) for {object_key}")

    async def get_connection(self, user_id: str) -> IbkrConnectionRecord | None:
        raw = await self._download(_connection_key(self._prefix, user_id))
        if raw is None:
            return None
        try:
            return IbkrConnectionRecord.model_validate_json(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            raise IbkrStoreError(f"Corrupt IBKR connection record: {exc}") from exc

    async def save_connection(self, user_id: str, record: IbkrConnectionRecord) -> None:
        payload = record.model_dump_json().encode("utf-8")
        await self._upload(_connection_key(self._prefix, user_id), payload, "application/json")

    async def delete_connection(self, user_id: str) -> None:
        await self._delete(_connection_key(self._prefix, user_id))

    async def get_snapshot(self, user_id: str) -> IbkrSnapshotDocument | None:
        raw = await self._download(_snapshot_key(self._prefix, user_id))
        if raw is None:
            return None
        try:
            return IbkrSnapshotDocument.model_validate_json(_decode_gzip_json(raw))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise IbkrStoreError(f"Corrupt IBKR snapshot record: {exc}") from exc

    async def save_snapshot(self, user_id: str, snapshot: IbkrSnapshotDocument) -> None:
        compressed = await asyncio.to_thread(_encode_gzip_json, snapshot.model_dump_json())
        await self._upload(
            _snapshot_key(self._prefix, user_id),
            compressed,
            "application/octet-stream",
        )

    async def delete_snapshot(self, user_id: str) -> None:
        await self._delete(_snapshot_key(self._prefix, user_id))


def build_ibkr_store(
    settings: Settings,
    http_client: httpx.AsyncClient,
    token_provider: GcsTokenProvider,
) -> IbkrStore:
    """Build the isolated IBKR store (AUTH_GCS_BUCKET in cloud, local dir in dev/test)."""
    bucket = settings.effective_ibkr_gcs_bucket
    prefix = settings.effective_ibkr_gcs_prefix
    if bucket:
        return GcsIbkrStore(
            bucket=bucket,
            prefix=prefix,
            http_client=http_client,
            token_provider=token_provider,
        )
    local_dir = settings.effective_ibkr_local_dir
    if local_dir:
        return LocalFileIbkrStore(base_dir=local_dir, prefix=prefix or "local")
    return NullIbkrStore()
