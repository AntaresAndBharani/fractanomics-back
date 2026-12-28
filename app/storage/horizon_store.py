from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from app.config import Settings
from app.storage.gcs_auth import (
    DEFAULT_METADATA_TOKEN_URL,
    GcsTokenError,
    GcsTokenProvider,
)

_DEFAULT_STORAGE_BASE_URL = "https://storage.googleapis.com"
_CACHE_KEY_RE = re.compile(r"^[a-f0-9]{16,64}$")


class HorizonStoreError(Exception):
    """Raised when reading or writing cached horizon simulation blobs fails."""


@dataclass(frozen=True, slots=True)
class HorizonCacheBlob:
    """Cached JSON payload paired with build timestamp."""

    payload: dict[str, Any]
    updated_at: datetime


class HorizonStore(Protocol):
    """Persistent storage contract for cached multi-horizon simulation responses."""

    async def load_cache(self, cache_key: str) -> HorizonCacheBlob | None:
        """Load cached horizon payload for `cache_key`, or None if absent."""

    async def save_cache(
        self,
        cache_key: str,
        payload: dict[str, Any],
        built_at: datetime,
    ) -> None:
        """Persist `payload` atomically for `cache_key`."""


def _normalize_prefix(prefix: str) -> str:
    return prefix.strip().strip("/")


def _parse_http_datetime(raw: str | None) -> datetime:
    if raw:
        try:
            parsed = parsedate_to_datetime(raw.strip())
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except (TypeError, ValueError):
            pass
        try:
            parsed_iso = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            return (
                parsed_iso.replace(tzinfo=UTC)
                if parsed_iso.tzinfo is None
                else parsed_iso.astimezone(UTC)
            )
        except ValueError:
            pass
    return datetime.now(UTC)


def _horizon_object_key(
    prefix: str,
    cache_key: str,
    folder: str = "candles-ondemand/horizons/1D",
) -> str:
    clean_key = cache_key.strip().lower()
    if not _CACHE_KEY_RE.fullmatch(clean_key):
        raise ValueError(f"Invalid horizon cache key '{cache_key}'.")
    clean_prefix = _normalize_prefix(prefix)
    clean_folder = folder.strip().strip("/") or "candles-ondemand/horizons/1D"
    filename = f"{clean_key}.json.gz"
    return (
        f"{clean_prefix}/{clean_folder}/{filename}"
        if clean_prefix
        else f"{clean_folder}/{filename}"
    )


def _encode_gz(payload: dict[str, Any], built_at: datetime) -> bytes:
    envelope = {
        "built_at": built_at.astimezone(UTC).isoformat(),
        "payload": payload,
    }
    raw = json.dumps(envelope, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return gzip.compress(raw, compresslevel=5)


def _decode_gz(raw_gz: bytes, fallback_updated_at: datetime) -> HorizonCacheBlob:
    raw = gzip.decompress(raw_gz)
    envelope = json.loads(raw.decode("utf-8"))
    if not isinstance(envelope, dict) or not isinstance(envelope.get("payload"), dict):
        raise HorizonStoreError("Corrupted horizon cache envelope.")
    built_raw = envelope.get("built_at")
    updated_at = (
        _parse_http_datetime(built_raw) if isinstance(built_raw, str) else fallback_updated_at
    )
    return HorizonCacheBlob(payload=envelope["payload"], updated_at=updated_at)


class NullHorizonStore:
    """No-op store when neither GCS bucket nor local directory is configured."""

    async def load_cache(self, cache_key: str) -> HorizonCacheBlob | None:
        _ = cache_key
        return None

    async def save_cache(
        self,
        cache_key: str,
        payload: dict[str, Any],
        built_at: datetime,
    ) -> None:
        _ = (cache_key, payload, built_at)


class LocalFileHorizonStore:
    """Local filesystem store using atomic `.json.gz` files for offline development."""

    def __init__(
        self,
        base_dir: str | Path,
        prefix: str = "local",
        folder: str = "candles-ondemand/horizons/1D",
    ) -> None:
        self._base_dir = Path(base_dir)
        self._prefix = prefix
        self._folder = folder

    def _path_for(self, cache_key: str) -> Path:
        try:
            key = _horizon_object_key(self._prefix, cache_key, self._folder)
        except ValueError as exc:
            raise HorizonStoreError(str(exc)) from exc
        return self._base_dir / key

    def _read_sync(self, path: Path) -> HorizonCacheBlob | None:
        if not path.exists():
            return None
        try:
            raw_gz = path.read_bytes()
            stat = path.stat()
            fallback_dt = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
            return _decode_gz(raw_gz, fallback_dt)
        except (OSError, ValueError, HorizonStoreError) as exc:
            raise HorizonStoreError(f"Failed reading local horizon cache '{path}': {exc}") from exc

    def _write_sync(self, path: Path, payload: dict[str, Any], built_at: datetime) -> None:
        raw_gz = _encode_gz(payload, built_at)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw_gz)
            ts = built_at.timestamp()
            os.utime(tmp_path, (ts, ts))
            os.replace(tmp_path, path)
        except OSError as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise HorizonStoreError(f"Failed writing local horizon cache '{path}': {exc}") from exc

    async def load_cache(self, cache_key: str) -> HorizonCacheBlob | None:
        return await asyncio.to_thread(self._read_sync, self._path_for(cache_key))

    async def save_cache(
        self,
        cache_key: str,
        payload: dict[str, Any],
        built_at: datetime,
    ) -> None:
        await asyncio.to_thread(self._write_sync, self._path_for(cache_key), payload, built_at)


class GcsHorizonStore:
    """Async GCS JSON API v1 store persisting horizon caches under candles-ondemand/horizons/1D/."""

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
        folder: str = "candles-ondemand/horizons/1D",
    ) -> None:
        clean_bucket = bucket.strip()
        if not clean_bucket:
            raise ValueError("GCS bucket name must not be empty")
        self._client = client
        self._bucket = clean_bucket
        self._prefix = prefix
        self._folder = folder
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
            raise HorizonStoreError(str(exc)) from exc

    def _safe_key(self, cache_key: str) -> str:
        try:
            return _horizon_object_key(self._prefix, cache_key, self._folder)
        except ValueError as exc:
            raise HorizonStoreError(str(exc)) from exc

    def _download_url(self, cache_key: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(self._safe_key(cache_key), safe="")
        return f"{self._storage_base_url}/download/storage/v1/b/{bucket_enc}/o/{obj_enc}?alt=media"

    def _upload_url(self, cache_key: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(self._safe_key(cache_key), safe="")
        return (
            f"{self._storage_base_url}/upload/storage/v1/b/{bucket_enc}/o"
            f"?uploadType=media&name={obj_enc}"
        )

    async def load_cache(self, cache_key: str) -> HorizonCacheBlob | None:
        url = self._download_url(cache_key)
        token = await self._get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept-Encoding": "identity",
        }
        try:
            response = await self._client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise HorizonStoreError(
                f"GCS read failed for horizon cache '{cache_key}': {exc}"
            ) from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            try:
                response = await self._client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                raise HorizonStoreError(
                    f"GCS read retry failed for horizon cache '{cache_key}': {exc}"
                ) from exc

        if response.status_code == 404:
            snippet = response.text.strip().replace("\n", " ")[:240]
            lowered = snippet.lower()
            if "<html" in lowered or ("bucket" in lowered and "no such object" not in lowered):
                raise HorizonStoreError(
                    f"GCS returned HTTP 404 loading horizon cache '{cache_key}': {snippet}"
                )
            return None
        if response.status_code != 200:
            raise HorizonStoreError(
                f"GCS returned HTTP {response.status_code} loading horizon cache '{cache_key}'"
            )

        fallback_dt = _parse_http_datetime(response.headers.get("last-modified"))
        try:
            return await asyncio.to_thread(_decode_gz, response.content, fallback_dt)
        except (OSError, ValueError, HorizonStoreError) as exc:
            raise HorizonStoreError(f"Failed decoding horizon cache '{cache_key}': {exc}") from exc

    async def save_cache(
        self,
        cache_key: str,
        payload: dict[str, Any],
        built_at: datetime,
    ) -> None:
        raw_gz = await asyncio.to_thread(_encode_gz, payload, built_at)
        url = self._upload_url(cache_key)
        token = await self._get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
        }
        try:
            response = await self._client.post(url, content=raw_gz, headers=headers)
        except httpx.HTTPError as exc:
            raise HorizonStoreError(
                f"GCS write failed for horizon cache '{cache_key}': {exc}"
            ) from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            try:
                response = await self._client.post(url, content=raw_gz, headers=headers)
            except httpx.HTTPError as exc:
                raise HorizonStoreError(
                    f"GCS write retry failed for horizon cache '{cache_key}': {exc}"
                ) from exc

        if response.status_code not in (200, 201):
            raise HorizonStoreError(
                f"GCS returned HTTP {response.status_code} saving horizon cache '{cache_key}'"
            )


def build_horizon_store(
    settings: Settings,
    client: httpx.AsyncClient,
    token_provider: GcsTokenProvider | None = None,
) -> HorizonStore:
    """Instantiate the persistent horizon cache store under the on-demand prefix."""
    if settings.history_gcs_bucket.strip():
        return GcsHorizonStore(
            client=client,
            bucket=settings.history_gcs_bucket,
            prefix=settings.effective_ondemand_gcs_prefix,
            access_token=settings.gcs_access_token,
            token_provider=token_provider,
            folder="candles-ondemand/horizons/1D",
        )
    if settings.history_local_dir.strip():
        return LocalFileHorizonStore(
            base_dir=settings.history_local_dir,
            prefix=settings.effective_ondemand_gcs_prefix,
            folder="candles-ondemand/horizons/1D",
        )
    return NullHorizonStore()


RECENT_ENTRIES_FOLDER = "candles-ondemand/recent-entries/1D"


def build_recent_entries_store(
    settings: Settings,
    client: httpx.AsyncClient,
    token_provider: GcsTokenProvider | None = None,
) -> HorizonStore:
    """Instantiate the persistent recent-entries cache store under the on-demand prefix."""
    if settings.history_gcs_bucket.strip():
        return GcsHorizonStore(
            client=client,
            bucket=settings.history_gcs_bucket,
            prefix=settings.effective_ondemand_gcs_prefix,
            access_token=settings.gcs_access_token,
            token_provider=token_provider,
            folder=RECENT_ENTRIES_FOLDER,
        )
    if settings.history_local_dir.strip():
        return LocalFileHorizonStore(
            base_dir=settings.history_local_dir,
            prefix=settings.effective_ondemand_gcs_prefix,
            folder=RECENT_ENTRIES_FOLDER,
        )
    return NullHorizonStore()
