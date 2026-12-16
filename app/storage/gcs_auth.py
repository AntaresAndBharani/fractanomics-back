from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import httpx

DEFAULT_METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)


class GcsTokenError(Exception):
    """Raised when obtaining a Google Cloud Storage OAuth access token fails."""


class GcsTokenProvider:
    """Async single-flight GCE metadata OAuth access token cache."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        access_token: str = "",
        metadata_token_url: str = DEFAULT_METADATA_TOKEN_URL,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._client = client
        self._static_access_token = access_token.strip()
        self._metadata_token_url = metadata_token_url
        self._clock = clock or time.monotonic
        self._cached_token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    @property
    def has_static_token(self) -> bool:
        return bool(self._static_access_token)

    async def get_access_token(self, *, force_refresh: bool = False) -> str:
        if self._static_access_token:
            return self._static_access_token

        now = self._clock()
        if not force_refresh and self._cached_token is not None and now < self._token_expires_at:
            return self._cached_token

        async with self._token_lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached_token is not None
                and now < self._token_expires_at
            ):
                return self._cached_token

            try:
                response = await self._client.get(
                    self._metadata_token_url,
                    headers={"Metadata-Flavor": "Google"},
                )
            except httpx.HTTPError as exc:
                raise GcsTokenError(
                    f"Failed reaching GCE metadata server for GCS token: {exc}"
                ) from exc

            if response.status_code != 200:
                raise GcsTokenError(
                    f"GCE metadata server returned HTTP {response.status_code} for GCS token"
                )

            try:
                payload: object = response.json()
            except ValueError as exc:
                raise GcsTokenError("Invalid JSON from GCE metadata server") from exc

            if not isinstance(payload, dict):
                raise GcsTokenError("Unexpected GCE metadata token payload")

            token_raw = payload.get("access_token")
            expires_raw = payload.get("expires_in", 3600)
            if not isinstance(token_raw, str) or not token_raw.strip():
                raise GcsTokenError("GCE metadata token payload missing access_token")

            expires_in = (
                int(expires_raw)
                if isinstance(expires_raw, int | float) and not isinstance(expires_raw, bool)
                else 3600
            )
            refresh_margin = 60 if expires_in > 120 else max(0, expires_in // 4)
            self._cached_token = token_raw.strip()
            self._token_expires_at = self._clock() + max(1, expires_in - refresh_margin)
            return self._cached_token
