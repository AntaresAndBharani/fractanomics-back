from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True, slots=True)
class CacheEntry[T]:
    """Internal cached payload with monotonic fetch timestamp and UTC wall timestamp."""

    value: T
    fetched_at_monotonic: float
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class CacheResult[T]:
    """Cache lookup result indicating freshness and optional stale warning."""

    value: T
    updated_at: datetime
    stale: bool
    warning: str | None = None


class TtlStaleCache[T]:
    """In-memory TTL cache with per-key single-flight locking and stale-on-error fallback."""

    def __init__(
        self,
        stale_max_age_seconds: int = 86400,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._stale_max_age_seconds = stale_max_age_seconds
        self._clock = clock or time.monotonic
        self._entries: dict[str, CacheEntry[T]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get_or_load(
        self,
        key: str,
        ttl_seconds: int,
        loader: Callable[[], Awaitable[T]],
    ) -> CacheResult[T]:
        existing = self._entries.get(key)
        now = self._clock()
        if existing is not None and (now - existing.fetched_at_monotonic) < ttl_seconds:
            return CacheResult(
                value=existing.value,
                updated_at=existing.updated_at,
                stale=False,
            )

        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            existing = self._entries.get(key)
            now = self._clock()
            if existing is not None and (now - existing.fetched_at_monotonic) < ttl_seconds:
                return CacheResult(
                    value=existing.value,
                    updated_at=existing.updated_at,
                    stale=False,
                )

            try:
                fresh = await loader()
            except Exception as exc:
                now_after_error = self._clock()
                if (
                    existing is not None
                    and (now_after_error - existing.fetched_at_monotonic)
                    <= self._stale_max_age_seconds
                ):
                    age_seconds = max(0, int(now_after_error - existing.fetched_at_monotonic))
                    return CacheResult(
                        value=existing.value,
                        updated_at=existing.updated_at,
                        stale=True,
                        warning=(
                            f"Serving cached data ({age_seconds}s old) "
                            f"after upstream failure: {exc}"
                        ),
                    )
                raise

            now_success = self._clock()
            updated_at = datetime.now(UTC)
            self._entries[key] = CacheEntry(
                value=fresh,
                fetched_at_monotonic=now_success,
                updated_at=updated_at,
            )
            return CacheResult(
                value=fresh,
                updated_at=updated_at,
                stale=False,
            )
