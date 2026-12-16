from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from app.config import Settings
from app.models import PortfolioDocument
from app.storage.gcs_auth import (
    DEFAULT_METADATA_TOKEN_URL,
    GcsTokenError,
    GcsTokenProvider,
)

_DEFAULT_STORAGE_BASE_URL = "https://storage.googleapis.com"


def _is_ascii_digits(value: str) -> bool:
    return bool(value) and value.isascii() and value.isdigit()


class PortfolioStoreError(Exception):
    """Raised when loading from or writing to persistent portfolio storage fails."""


class PortfolioConflictError(PortfolioStoreError):
    """Raised when a conditional portfolio write fails due to CAS version mismatch."""


@dataclass(frozen=True, slots=True)
class StoredPortfolio:
    """Loaded or persisted portfolio document paired with its opaque CAS version."""

    document: PortfolioDocument
    version: str


class PortfolioStore(Protocol):
    """Persistent CAS storage contract for hashed-key portfolio workspaces."""

    async def load(self, key_hash: str) -> StoredPortfolio | None:
        """Load the stored portfolio for `key_hash`, or None if it does not exist yet."""

    async def save(
        self,
        key_hash: str,
        document: PortfolioDocument,
        expected_version: str,
    ) -> StoredPortfolio:
        """Persist `document` conditionally when current generation matches `expected_version`."""


def _normalize_prefix(prefix: str) -> str:
    return prefix.strip().strip("/")


def _portfolio_object_key(prefix: str, key_hash: str) -> str:
    clean_hash = key_hash.strip().lower()
    clean_prefix = _normalize_prefix(prefix)
    if clean_prefix:
        return f"{clean_prefix}/portfolios/{clean_hash}.json"
    return f"portfolios/{clean_hash}.json"


class NullPortfolioStore:
    """Fallback store when neither GCS bucket nor local directory is configured."""

    async def load(self, key_hash: str) -> StoredPortfolio | None:
        _ = key_hash
        raise PortfolioStoreError(
            "No persistent portfolio store is configured "
            "(set PORTFOLIO_GCS_BUCKET/HISTORY_GCS_BUCKET or "
            "PORTFOLIO_LOCAL_DIR/HISTORY_LOCAL_DIR)."
        )

    async def save(
        self,
        key_hash: str,
        document: PortfolioDocument,
        expected_version: str,
    ) -> StoredPortfolio:
        _ = (key_hash, document, expected_version)
        raise PortfolioStoreError(
            "No persistent portfolio store is configured "
            "(set PORTFOLIO_GCS_BUCKET/HISTORY_GCS_BUCKET or "
            "PORTFOLIO_LOCAL_DIR/HISTORY_LOCAL_DIR)."
        )


class LocalFilePortfolioStore:
    """Local filesystem portfolio store with per-key locked atomic CAS versioning."""

    def __init__(self, base_dir: str | Path, prefix: str = "local") -> None:
        self._base_dir = Path(base_dir)
        self._prefix = prefix
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, key_hash: str) -> asyncio.Lock:
        lock = self._locks.get(key_hash)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key_hash] = lock
        return lock

    def _path_for(self, key_hash: str) -> Path:
        return self._base_dir / _portfolio_object_key(self._prefix, key_hash)

    def _read_sync(self, path: Path) -> StoredPortfolio | None:
        if not path.exists():
            return None
        try:
            raw_text = path.read_text(encoding="utf-8")
            envelope = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PortfolioStoreError(f"Failed reading local portfolio '{path}': {exc}") from exc

        if not isinstance(envelope, dict):
            raise PortfolioStoreError(f"Corrupted local portfolio envelope at '{path}'.")
        version_raw = envelope.get("version")
        portfolio_raw = envelope.get("portfolio")
        if not isinstance(version_raw, str) or not _is_ascii_digits(version_raw):
            raise PortfolioStoreError(f"Corrupted local portfolio version at '{path}'.")
        try:
            doc = PortfolioDocument.model_validate(portfolio_raw)
        except ValueError as exc:
            raise PortfolioStoreError(
                f"Corrupted local portfolio payload at '{path}': {exc}"
            ) from exc
        return StoredPortfolio(document=doc, version=version_raw)

    def _write_cas_sync(
        self,
        path: Path,
        document: PortfolioDocument,
        expected_version: str,
    ) -> StoredPortfolio:
        if not _is_ascii_digits(expected_version):
            raise PortfolioStoreError("Expected version must be a numeric generation string.")

        existing = self._read_sync(path)
        if existing is None:
            if expected_version != "0":
                raise PortfolioConflictError(
                    "Portfolio does not exist yet; expected If-Match '0' for creation."
                )
            next_version = "1"
        else:
            if expected_version != existing.version:
                raise PortfolioConflictError(
                    f"Portfolio version conflict (expected {expected_version}, "
                    f"current {existing.version})."
                )
            next_version = str(int(existing.version) + 1)

        envelope = {
            "version": next_version,
            "portfolio": document.model_dump(mode="json"),
        }
        payload_bytes = json.dumps(envelope, separators=(",", ":")).encode("utf-8")

        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload_bytes)
            os.replace(tmp_path, path)
        except OSError as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise PortfolioStoreError(f"Failed writing local portfolio '{path}': {exc}") from exc

        return StoredPortfolio(document=document, version=next_version)

    async def load(self, key_hash: str) -> StoredPortfolio | None:
        async with self._lock_for(key_hash):
            return await asyncio.to_thread(self._read_sync, self._path_for(key_hash))

    async def save(
        self,
        key_hash: str,
        document: PortfolioDocument,
        expected_version: str,
    ) -> StoredPortfolio:
        async with self._lock_for(key_hash):
            return await asyncio.to_thread(
                self._write_cas_sync,
                self._path_for(key_hash),
                document,
                expected_version,
            )


class GcsPortfolioStore:
    """Async zero-dependency GCS JSON API v1 portfolio store using ifGenerationMatch CAS."""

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
            raise ValueError("GCS bucket name must not be empty")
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
            raise PortfolioStoreError(str(exc)) from exc

    def _download_url(self, key_hash: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(_portfolio_object_key(self._prefix, key_hash), safe="")
        return f"{self._storage_base_url}/download/storage/v1/b/{bucket_enc}/o/{obj_enc}?alt=media"

    def _upload_url(self, key_hash: str, expected_version: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(_portfolio_object_key(self._prefix, key_hash), safe="")
        gen_enc = quote(expected_version, safe="")
        return (
            f"{self._storage_base_url}/upload/storage/v1/b/{bucket_enc}/o"
            f"?uploadType=media&name={obj_enc}&ifGenerationMatch={gen_enc}"
        )

    async def load(self, key_hash: str) -> StoredPortfolio | None:
        url = self._download_url(key_hash)
        token = await self._get_access_token()
        try:
            response = await self._client.get(url, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise PortfolioStoreError(f"GCS portfolio read failed: {exc}") from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            try:
                response = await self._client.get(url, headers={"Authorization": f"Bearer {token}"})
            except httpx.HTTPError as exc:
                raise PortfolioStoreError(f"GCS portfolio read retry failed: {exc}") from exc

        if response.status_code == 404:
            snippet = response.text.strip().replace("\n", " ")[:240]
            lowered = snippet.lower()
            logging.getLogger(__name__).warning(
                "GCS 404 loading portfolio '%s' (bucket=%s, key=%s, body=%s)",
                key_hash[:12],
                self._bucket,
                _portfolio_object_key(self._prefix, key_hash),
                snippet,
            )
            if "<html" in lowered or ("bucket" in lowered and "no such object" not in lowered):
                raise PortfolioStoreError(f"GCS returned HTTP 404 loading portfolio: {snippet}")
            return None

        if response.status_code != 200:
            raise PortfolioStoreError(
                f"GCS returned HTTP {response.status_code} loading portfolio '{key_hash[:12]}'"
            )

        generation = response.headers.get("x-goog-generation", "").strip()
        if not _is_ascii_digits(generation):
            raise PortfolioStoreError(
                "GCS portfolio download response missing valid x-goog-generation header."
            )

        try:
            document = PortfolioDocument.model_validate_json(response.content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PortfolioStoreError(f"Failed to parse stored portfolio JSON: {exc}") from exc

        return StoredPortfolio(document=document, version=generation)

    async def save(
        self,
        key_hash: str,
        document: PortfolioDocument,
        expected_version: str,
    ) -> StoredPortfolio:
        if not _is_ascii_digits(expected_version):
            raise PortfolioStoreError("Expected GCS generation must be a numeric string.")

        url = self._upload_url(key_hash, expected_version)
        payload_bytes = document.model_dump_json().encode("utf-8")
        token = await self._get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            response = await self._client.post(url, content=payload_bytes, headers=headers)
        except httpx.HTTPError as exc:
            raise PortfolioStoreError(f"GCS portfolio write failed: {exc}") from exc

        if response.status_code == 401 and not self._token_provider.has_static_token:
            token = await self._get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            try:
                response = await self._client.post(url, content=payload_bytes, headers=headers)
            except httpx.HTTPError as exc:
                raise PortfolioStoreError(f"GCS portfolio write retry failed: {exc}") from exc

        if response.status_code == 412:
            raise PortfolioConflictError(
                "Portfolio version conflict (remote workspace was updated concurrently)."
            )

        if response.status_code not in (200, 201):
            raise PortfolioStoreError(
                f"GCS returned HTTP {response.status_code} saving portfolio '{key_hash[:12]}'"
            )

        try:
            meta: object = response.json()
        except ValueError as exc:
            raise PortfolioStoreError("GCS upload response did not return JSON metadata.") from exc

        if not isinstance(meta, dict):
            raise PortfolioStoreError("Unexpected GCS upload metadata response shape.")

        generation_raw = meta.get("generation")
        generation = str(generation_raw).strip() if generation_raw is not None else ""
        if not _is_ascii_digits(generation):
            raise PortfolioStoreError("GCS upload metadata missing numeric 'generation' field.")

        return StoredPortfolio(document=document, version=generation)


def build_portfolio_store(
    settings: Settings,
    client: httpx.AsyncClient,
    token_provider: GcsTokenProvider | None = None,
) -> PortfolioStore:
    """Instantiate the configured persistent portfolio store from settings."""
    bucket = settings.effective_portfolio_gcs_bucket
    prefix = settings.effective_portfolio_gcs_prefix
    if bucket:
        return GcsPortfolioStore(
            client=client,
            bucket=bucket,
            prefix=prefix,
            access_token=settings.gcs_access_token,
            token_provider=token_provider,
        )
    local_dir = settings.effective_portfolio_local_dir
    if local_dir:
        return LocalFilePortfolioStore(
            base_dir=local_dir,
            prefix=prefix,
        )
    return NullPortfolioStore()
