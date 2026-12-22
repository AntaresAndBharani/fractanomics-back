from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from app.config import Settings
from app.storage.gcs_auth import (
    DEFAULT_METADATA_TOKEN_URL,
    GcsTokenError,
    GcsTokenProvider,
)

_DEFAULT_STORAGE_BASE_URL = "https://storage.googleapis.com"
_BUNDLE_SCOPE_RE = re.compile(r"^(index:[A-Z0-9_-]{1,32}|tab:[a-z_]{1,32})(__p\d{1,3}of\d{1,3})?$")


class BundleStoreError(Exception):
    """Raised when reading or writing pre-gzipped market candle bundles fails."""


@dataclass(frozen=True, slots=True)
class BundleBlob:
    """Raw pre-gzipped market candle bundle payload paired with ETag and build timestamp."""

    payload_gz: bytes
    etag: str
    updated_at: datetime


class BundleStore(Protocol):
    """Persistent storage contract for pre-gzipped 1D market candle bundles."""

    async def load_bundle(self, scope: str) -> BundleBlob | None:
        """Load the stored gzipped bundle for `scope`, or None if absent."""

    async def save_bundle(self, scope: str, payload_gz: bytes, built_at: datetime) -> BundleBlob:
        """Persist `payload_gz` atomically for `scope` and return the saved blob metadata."""


def _normalize_prefix(prefix: str) -> str:
    return prefix.strip().strip("/")


def _normalize_etag(raw: str | None, payload_gz: bytes) -> str:
    if raw:
        cleaned = raw.strip()
        if cleaned.startswith("W/"):
            cleaned = cleaned[2:].strip()
        cleaned = cleaned.strip('"').strip()
        if cleaned:
            return f'"{cleaned}"'
    digest = hashlib.sha256(payload_gz).hexdigest()[:16]
    return f'"{digest}"'


def _parse_http_datetime(raw: str | None) -> datetime:
    if raw:
        try:
            parsed = parsedate_to_datetime(raw.strip())
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC)
        except (TypeError, ValueError):
            pass
        try:
            parsed_iso = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
            if parsed_iso.tzinfo is None:
                return parsed_iso.replace(tzinfo=UTC)
            return parsed_iso.astimezone(UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def _bundle_object_key(
    prefix: str,
    scope: str,
    folder: str = "candles-ondemand/bundles/1D",
) -> str:
    clean_scope = scope.strip()
    if not _BUNDLE_SCOPE_RE.fullmatch(clean_scope):
        raise ValueError(
            f"Invalid bundle scope '{scope}'. Expected 'index:<INDEX>' or 'tab:<group>'."
        )
    filename = f"{clean_scope.replace(':', '__')}.json.gz"
    clean_prefix = _normalize_prefix(prefix)
    clean_folder = folder.strip().strip("/") or "candles-ondemand/bundles/1D"
    if clean_prefix:
        return f"{clean_prefix}/{clean_folder}/{filename}"
    return f"{clean_folder}/{filename}"


class NullBundleStore:
    """Fallback store when neither GCS bucket nor local directory is configured."""

    async def load_bundle(self, scope: str) -> BundleBlob | None:
        _ = scope
        return None

    async def save_bundle(self, scope: str, payload_gz: bytes, built_at: datetime) -> BundleBlob:
        _ = (scope, payload_gz, built_at)
        raise BundleStoreError(
            "No persistent bundle store is configured "
            "(set HISTORY_GCS_BUCKET or HISTORY_LOCAL_DIR)."
        )


class LocalFileBundleStore:
    """Local filesystem store using atomic raw `.json.gz` files for offline development."""

    def __init__(
        self,
        base_dir: str | Path,
        prefix: str = "local",
        folder: str = "candles-ondemand/bundles/1D",
    ) -> None:
        self._base_dir = Path(base_dir)
        self._prefix = prefix
        self._folder = folder

    def _path_for(self, scope: str) -> Path:
        try:
            key = _bundle_object_key(self._prefix, scope, self._folder)
        except ValueError as exc:
            raise BundleStoreError(str(exc)) from exc
        return self._base_dir / key

    def _read_sync(self, path: Path) -> BundleBlob | None:
        if not path.exists():
            return None
        try:
            raw_bytes = path.read_bytes()
            stat = path.stat()
        except OSError as exc:
            raise BundleStoreError(f"Failed reading local bundle '{path}': {exc}") from exc
        updated_at = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
        return BundleBlob(
            payload_gz=raw_bytes,
            etag=_normalize_etag(None, raw_bytes),
            updated_at=updated_at,
        )

    def _write_sync(self, path: Path, payload_gz: bytes, built_at: datetime) -> BundleBlob:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload_gz)
            ts = built_at.timestamp()
            os.utime(tmp_path, (ts, ts))
            os.replace(tmp_path, path)
        except OSError as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise BundleStoreError(f"Failed writing local bundle '{path}': {exc}") from exc
        return BundleBlob(
            payload_gz=payload_gz,
            etag=_normalize_etag(None, payload_gz),
            updated_at=built_at.astimezone(UTC),
        )

    async def load_bundle(self, scope: str) -> BundleBlob | None:
        return await asyncio.to_thread(self._read_sync, self._path_for(scope))

    async def save_bundle(self, scope: str, payload_gz: bytes, built_at: datetime) -> BundleBlob:
        return await asyncio.to_thread(
            self._write_sync, self._path_for(scope), payload_gz, built_at
        )


class GcsBundleStore:
    """Async GCS JSON API v1 store persisting raw pre-gzipped candle bundles without transcoding."""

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
        folder: str = "candles-ondemand/bundles/1D",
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
            raise BundleStoreError(str(exc)) from exc

    def _safe_key(self, scope: str) -> str:
        try:
            return _bundle_object_key(self._prefix, scope, self._folder)
        except ValueError as exc:
            raise BundleStoreError(str(exc)) from exc

    def _download_url(self, scope: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(self._safe_key(scope), safe="")
        return f"{self._storage_base_url}/download/storage/v1/b/{bucket_enc}/o/{obj_enc}?alt=media"

    def _upload_url(self, scope: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(self._safe_key(scope), safe="")
        return (
            f"{self._storage_base_url}/upload/storage/v1/b/{bucket_enc}/o"
            f"?uploadType=media&name={obj_enc}"
        )

    async def load_bundle(self, scope: str) -> BundleBlob | None:
        url = self._download_url(scope)
        token = await self._get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept-Encoding": "identity",
        }
        try:
            response = await self._client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise BundleStoreError(f"GCS read failed for bundle '{scope}': {exc}") from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            try:
                response = await self._client.get(url, headers=headers)
            except httpx.HTTPError as exc:
                raise BundleStoreError(
                    f"GCS read retry failed for bundle '{scope}': {exc}"
                ) from exc

        if response.status_code == 404:
            snippet = response.text.strip().replace("\n", " ")[:240]
            lowered = snippet.lower()
            if "<html" in lowered or ("bucket" in lowered and "no such object" not in lowered):
                raise BundleStoreError(f"GCS returned HTTP 404 loading bundle '{scope}': {snippet}")
            return None
        if response.status_code != 200:
            raise BundleStoreError(
                f"GCS returned HTTP {response.status_code} loading bundle '{scope}'"
            )

        payload_gz = response.content
        etag = _normalize_etag(
            response.headers.get("etag") or response.headers.get("x-goog-generation"),
            payload_gz,
        )
        updated_at = _parse_http_datetime(
            response.headers.get("x-goog-meta-built-at") or response.headers.get("last-modified")
        )
        return BundleBlob(payload_gz=payload_gz, etag=etag, updated_at=updated_at)

    async def save_bundle(self, scope: str, payload_gz: bytes, built_at: datetime) -> BundleBlob:
        url = self._upload_url(scope)
        token = await self._get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            # Store as raw opaque bytes so GCS never auto-decompresses on download.
            "Content-Type": "application/octet-stream",
        }
        try:
            response = await self._client.post(url, content=payload_gz, headers=headers)
        except httpx.HTTPError as exc:
            raise BundleStoreError(f"GCS write failed for bundle '{scope}': {exc}") from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            try:
                response = await self._client.post(url, content=payload_gz, headers=headers)
            except httpx.HTTPError as exc:
                raise BundleStoreError(
                    f"GCS write retry failed for bundle '{scope}': {exc}"
                ) from exc

        if response.status_code not in (200, 201):
            raise BundleStoreError(
                f"GCS returned HTTP {response.status_code} saving bundle '{scope}'"
            )

        etag_raw: str | None = None
        updated_at = built_at.astimezone(UTC)
        try:
            meta = response.json()
            if isinstance(meta, dict):
                etag_raw = meta.get("etag") or meta.get("generation")
                if isinstance(meta.get("updated"), str):
                    updated_at = _parse_http_datetime(meta["updated"])
        except ValueError:
            pass
        return BundleBlob(
            payload_gz=payload_gz,
            etag=_normalize_etag(str(etag_raw) if etag_raw is not None else None, payload_gz),
            updated_at=updated_at,
        )


def build_bundle_store(
    settings: Settings,
    client: httpx.AsyncClient,
    token_provider: GcsTokenProvider | None = None,
) -> BundleStore:
    """Instantiate the persistent market candle bundle store under the on-demand prefix."""
    if settings.history_gcs_bucket.strip():
        return GcsBundleStore(
            client=client,
            bucket=settings.history_gcs_bucket,
            prefix=settings.effective_ondemand_gcs_prefix,
            access_token=settings.gcs_access_token,
            token_provider=token_provider,
            folder="candles-ondemand/bundles/1D",
        )
    if settings.history_local_dir.strip():
        return LocalFileBundleStore(
            base_dir=settings.history_local_dir,
            prefix=settings.effective_ondemand_gcs_prefix,
            folder="candles-ondemand/bundles/1D",
        )
    return NullBundleStore()
