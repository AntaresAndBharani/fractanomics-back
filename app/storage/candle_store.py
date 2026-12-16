from __future__ import annotations

import asyncio
import gzip
import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

from app.config import Settings
from app.instruments import validate_dynamic_symbol
from app.models import DailyHistorySnapshot
from app.storage.gcs_auth import (
    DEFAULT_METADATA_TOKEN_URL,
    GcsTokenError,
    GcsTokenProvider,
)

_DEFAULT_METADATA_TOKEN_URL = DEFAULT_METADATA_TOKEN_URL
_DEFAULT_STORAGE_BASE_URL = "https://storage.googleapis.com"


class CandleStoreError(Exception):
    """Raised when loading from or writing to persistent 1D candle storage fails."""


class CandleStore(Protocol):
    """Persistent storage contract for canonical 1D full-history asset snapshots."""

    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        """Load the stored 1D history snapshot for `symbol`, or None if absent."""

    async def save_daily(self, snapshot: DailyHistorySnapshot) -> None:
        """Persist the canonical 1D history snapshot atomically."""


def _normalize_prefix(prefix: str) -> str:
    return prefix.strip().strip("/")


def _object_key(prefix: str, symbol: str, folder: str = "candles/1D") -> str:
    clean_symbol = validate_dynamic_symbol(symbol)
    clean_prefix = _normalize_prefix(prefix)
    clean_folder = folder.strip().strip("/") or "candles/1D"
    if clean_prefix:
        return f"{clean_prefix}/{clean_folder}/{clean_symbol}.json.gz"
    return f"{clean_folder}/{clean_symbol}.json.gz"


def _decode_gzip_json(raw_bytes: bytes) -> DailyHistorySnapshot:
    payload_bytes = raw_bytes
    if len(raw_bytes) >= 2 and raw_bytes[:2] == b"\x1f\x8b":
        try:
            payload_bytes = gzip.decompress(raw_bytes)
        except OSError as exc:
            raise CandleStoreError(f"Failed to decompress gzipped candle snapshot: {exc}") from exc
    try:
        return DailyHistorySnapshot.model_validate_json(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CandleStoreError(f"Failed to parse daily history snapshot JSON: {exc}") from exc


def _encode_gzip_json(snapshot: DailyHistorySnapshot) -> bytes:
    raw = snapshot.model_dump_json().encode("utf-8")
    return gzip.compress(raw, compresslevel=6)


class NullCandleStore:
    """Fallback store when neither GCS bucket nor local directory is configured."""

    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        _ = symbol
        return None

    async def save_daily(self, snapshot: DailyHistorySnapshot) -> None:
        _ = snapshot
        raise CandleStoreError(
            "No persistent 1D candle store is configured "
            "(set HISTORY_GCS_BUCKET or HISTORY_LOCAL_DIR)."
        )


class LocalFileCandleStore:
    """Local filesystem store using atomic gzipped JSON files for offline development."""

    def __init__(
        self,
        base_dir: str | Path,
        prefix: str = "local",
        folder: str = "candles/1D",
    ) -> None:
        self._base_dir = Path(base_dir)
        self._prefix = prefix
        self._folder = folder

    def _path_for(self, symbol: str) -> Path:
        try:
            key = _object_key(self._prefix, symbol, self._folder)
        except ValueError as exc:
            raise CandleStoreError(str(exc)) from exc
        return self._base_dir / key

    def _read_sync(self, path: Path) -> DailyHistorySnapshot | None:
        if not path.exists():
            return None
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            raise CandleStoreError(f"Failed reading local snapshot '{path}': {exc}") from exc
        return _decode_gzip_json(raw_bytes)

    def _write_sync(self, path: Path, payload: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
            os.replace(tmp_path, path)
        except OSError as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise CandleStoreError(f"Failed writing local snapshot '{path}': {exc}") from exc

    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        return await asyncio.to_thread(self._read_sync, self._path_for(symbol))

    async def save_daily(self, snapshot: DailyHistorySnapshot) -> None:
        encoded = _encode_gzip_json(snapshot)
        await asyncio.to_thread(self._write_sync, self._path_for(snapshot.symbol), encoded)


class GcsCandleStore:
    """Async zero-dependency GCS JSON API v1 candle store using GCE Metadata tokens."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        bucket: str,
        prefix: str = "cert",
        access_token: str = "",
        metadata_token_url: str = _DEFAULT_METADATA_TOKEN_URL,
        storage_base_url: str = _DEFAULT_STORAGE_BASE_URL,
        clock: Callable[[], float] | None = None,
        token_provider: GcsTokenProvider | None = None,
        folder: str = "candles/1D",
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

    @property
    def _static_access_token(self) -> str:
        return self._token_provider._static_access_token

    @property
    def _cached_token(self) -> str | None:
        return self._token_provider._cached_token

    @_cached_token.setter
    def _cached_token(self, value: str | None) -> None:
        self._token_provider._cached_token = value

    @property
    def _token_expires_at(self) -> float:
        return self._token_provider._token_expires_at

    @_token_expires_at.setter
    def _token_expires_at(self, value: float) -> None:
        self._token_provider._token_expires_at = value

    async def _get_access_token(self, *, force_refresh: bool = False) -> str:
        try:
            return await self._token_provider.get_access_token(force_refresh=force_refresh)
        except GcsTokenError as exc:
            raise CandleStoreError(str(exc)) from exc

    def _safe_key(self, symbol: str) -> str:
        try:
            return _object_key(self._prefix, symbol, self._folder)
        except ValueError as exc:
            raise CandleStoreError(str(exc)) from exc

    def _download_url(self, symbol: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(self._safe_key(symbol), safe="")
        return f"{self._storage_base_url}/download/storage/v1/b/{bucket_enc}/o/{obj_enc}?alt=media"

    def _upload_url(self, symbol: str) -> str:
        bucket_enc = quote(self._bucket, safe="")
        obj_enc = quote(self._safe_key(symbol), safe="")
        return (
            f"{self._storage_base_url}/upload/storage/v1/b/{bucket_enc}/o"
            f"?uploadType=media&name={obj_enc}"
        )

    async def load_daily(self, symbol: str) -> DailyHistorySnapshot | None:
        url = self._download_url(symbol)
        token = await self._get_access_token()
        try:
            response = await self._client.get(url, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise CandleStoreError(f"GCS read failed for '{symbol}': {exc}") from exc

        if response.status_code == 401 and not self._static_access_token:
            token = await self._get_access_token(force_refresh=True)
            try:
                response = await self._client.get(url, headers={"Authorization": f"Bearer {token}"})
            except httpx.HTTPError as exc:
                raise CandleStoreError(f"GCS read retry failed for '{symbol}': {exc}") from exc

        if response.status_code == 404:
            snippet = response.text.strip().replace("\n", " ")[:240]
            lowered = snippet.lower()
            logging.getLogger(__name__).warning(
                "GCS 404 loading '%s' (bucket=%s, key=%s, final_url=%s, body=%s)",
                symbol,
                self._bucket,
                self._safe_key(symbol),
                str(response.url),
                snippet,
            )
            if "<html" in lowered or ("bucket" in lowered and "no such object" not in lowered):
                raise CandleStoreError(
                    f"GCS returned HTTP 404 loading '{symbol}' snapshot: {snippet}"
                )
            return None
        if response.status_code != 200:
            raise CandleStoreError(
                f"GCS returned HTTP {response.status_code} loading '{symbol}' snapshot"
            )
        return _decode_gzip_json(response.content)

    async def save_daily(self, snapshot: DailyHistorySnapshot) -> None:
        url = self._upload_url(snapshot.symbol)
        encoded = _encode_gzip_json(snapshot)
        token = await self._get_access_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/gzip",
        }
        try:
            response = await self._client.post(url, content=encoded, headers=headers)
        except httpx.HTTPError as exc:
            raise CandleStoreError(f"GCS write failed for '{snapshot.symbol}': {exc}") from exc

        if response.status_code == 401 and not self._static_access_token:
            token = await self._get_access_token(force_refresh=True)
            headers["Authorization"] = f"Bearer {token}"
            try:
                response = await self._client.post(url, content=encoded, headers=headers)
            except httpx.HTTPError as exc:
                raise CandleStoreError(
                    f"GCS write retry failed for '{snapshot.symbol}': {exc}"
                ) from exc

        if response.status_code not in (200, 201):
            raise CandleStoreError(
                f"GCS returned HTTP {response.status_code} saving '{snapshot.symbol}' snapshot"
            )


def build_candle_store(
    settings: Settings,
    client: httpx.AsyncClient,
    token_provider: GcsTokenProvider | None = None,
) -> CandleStore:
    """Instantiate the configured persistent 1D history store from settings."""
    if settings.history_gcs_bucket.strip():
        return GcsCandleStore(
            client=client,
            bucket=settings.history_gcs_bucket,
            prefix=settings.history_gcs_prefix,
            access_token=settings.gcs_access_token,
            token_provider=token_provider,
            folder="candles/1D",
        )
    if settings.history_local_dir.strip():
        return LocalFileCandleStore(
            base_dir=settings.history_local_dir,
            prefix=settings.history_gcs_prefix,
            folder="candles/1D",
        )
    return NullCandleStore()


def build_ondemand_candle_store(
    settings: Settings,
    client: httpx.AsyncClient,
    token_provider: GcsTokenProvider | None = None,
) -> CandleStore:
    """Instantiate the isolated persistent 1D cache for user-searched on-demand instruments."""
    if settings.history_gcs_bucket.strip():
        return GcsCandleStore(
            client=client,
            bucket=settings.history_gcs_bucket,
            prefix=settings.effective_ondemand_gcs_prefix,
            access_token=settings.gcs_access_token,
            token_provider=token_provider,
            folder="candles-ondemand/1D",
        )
    if settings.history_local_dir.strip():
        return LocalFileCandleStore(
            base_dir=settings.history_local_dir,
            prefix=settings.effective_ondemand_gcs_prefix,
            folder="candles-ondemand/1D",
        )
    return NullCandleStore()
