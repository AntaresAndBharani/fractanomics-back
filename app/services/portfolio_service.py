from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime

from app.models import PortfolioDocument
from app.storage.portfolio_store import PortfolioStore, StoredPortfolio

_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_MIN_UNIQUE_KEY_CHARS = 8


class InvalidPortfolioKeyError(ValueError):
    """Raised when the caller supplies a missing, malformed, or low-entropy workspace key."""


class InvalidIfMatchError(ValueError):
    """Raised when the If-Match header is missing or malformed for conditional portfolio saves."""


class PortfolioNotFoundError(Exception):
    """Raised when no portfolio exists yet for the supplied workspace key."""


def validate_and_hash_key(raw_key: str | None) -> str:
    """Validate X-Portfolio-Key entropy/format and return its SHA-256 hex digest.

    Never echoes or logs the raw key to avoid leaking capability secrets.
    """
    if raw_key is None or not raw_key:
        raise InvalidPortfolioKeyError("Missing X-Portfolio-Key header.")
    if not _KEY_PATTERN.fullmatch(raw_key):
        raise InvalidPortfolioKeyError(
            "X-Portfolio-Key must be 32-128 URL-safe ASCII characters ([A-Za-z0-9_-])."
        )
    if len(set(raw_key)) < _MIN_UNIQUE_KEY_CHARS:
        raise InvalidPortfolioKeyError(
            f"X-Portfolio-Key must contain at least {_MIN_UNIQUE_KEY_CHARS} unique characters."
        )
    return hashlib.sha256(raw_key.encode("ascii")).hexdigest()


def parse_if_match_version(raw_if_match: str | None) -> str:
    """Parse an ETag / numeric generation header into an unsigned GCS generation string."""
    if raw_if_match is None:
        raise InvalidIfMatchError("Missing required If-Match header ('0' for initial create).")
    cleaned = raw_if_match.strip()
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1]
    if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
        raise InvalidIfMatchError("If-Match must be a non-negative integer generation or ETag.")
    return cleaned


class PortfolioService:
    """Application service for validating and persisting hashed-key workspace portfolios."""

    def __init__(self, store: PortfolioStore) -> None:
        self._store = store

    async def get_portfolio(self, key_hash: str) -> StoredPortfolio:
        stored = await self._store.load(key_hash)
        if stored is None:
            raise PortfolioNotFoundError("No portfolio exists yet for this workspace key.")
        return stored

    async def save_portfolio(
        self,
        key_hash: str,
        document: PortfolioDocument,
        expected_version: str,
    ) -> StoredPortfolio:
        stamped_doc = document.model_copy(update={"updated_at": datetime.now(UTC)})
        return await self._store.save(
            key_hash=key_hash,
            document=stamped_doc,
            expected_version=expected_version,
        )
