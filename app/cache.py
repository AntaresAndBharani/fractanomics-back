from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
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
    """In-memory TTL cache with per-key single-flight locking, LRU bounds, and stale fallback."""

    def __init__(
        self,
        stale_max_age_seconds: int = 86400,
        clock: Callable[[], float] | None = None,
        max_entries: int | None = None,
    ) -> None:
        if max_entries is not None and max_entries <= 0:
            raise ValueError("max_entries must be positive when provided")
        self._stale_max_age_seconds = stale_max_age_seconds
        self._clock = clock or time.monotonic
        self._max_entries = max_entries
        self._entries: OrderedDict[str, CacheEntry[T]] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}

    def _evict_if_needed(self) -> None:
        if self._max_entries is None:
            return
        while len(self._entries) > self._max_entries:
            evicted_key, _ = self._entries.popitem(last=False)
            lock = self._locks.get(evicted_key)
            if lock is not None and not lock.locked():
                self._locks.pop(evicted_key, None)

    def _prune_idle_locks(self) -> None:
        if self._max_entries is None or len(self._locks) <= self._max_entries * 2:
            return
        stale_lock_keys = [
            key
            for key, lock in self._locks.items()
            if key not in self._entries and not lock.locked()
        ]
        for key in stale_lock_keys:
            self._locks.pop(key, None)

    async def get_or_load(
        self,
        key: str,
        ttl_seconds: int,
        loader: Callable[[], Awaitable[T]],
    ) -> CacheResult[T]:
        existing = self._entries.get(key)
        now = self._clock()
        if existing is not None and (now - existing.fetched_at_monotonic) < ttl_seconds:
            self._entries.move_to_end(key)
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
                self._entries.move_to_end(key)
                return CacheResult(
                    value=existing.value,
                    updated_at=existing.updated_at,
                    stale=False,
                )

            try:
                fresh = await loader()
            except Exception as exc:
                # Failed loads never create entries, so prune here too; otherwise a stream of
                # distinct always-failing keys would grow `_locks` without bound.
                self._prune_idle_locks()
                now_after_error = self._clock()
                if (
                    existing is not None
                    and (now_after_error - existing.fetched_at_monotonic)
                    <= self._stale_max_age_seconds
                ):
                    self._entries.move_to_end(key)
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
            self._entries.move_to_end(key)
            self._evict_if_needed()
            self._prune_idle_locks()
            return CacheResult(
                value=fresh,
                updated_at=updated_at,
                stale=False,
            )
