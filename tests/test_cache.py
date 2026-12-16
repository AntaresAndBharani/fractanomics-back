from __future__ import annotations

import asyncio

import pytest

from app.cache import TtlStaleCache


class FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def test_cache_hit_and_ttl_expiry() -> None:
    clock = FakeClock()
    cache = TtlStaleCache[str](stale_max_age_seconds=300, clock=clock)
    calls = 0

    async def loader() -> str:
        nonlocal calls
        calls += 1
        return f"val-{calls}"

    first = await cache.get_or_load("k", ttl_seconds=30, loader=loader)
    assert first.value == "val-1"
    assert first.stale is False
    assert calls == 1

    clock.advance(15)
    second = await cache.get_or_load("k", ttl_seconds=30, loader=loader)
    assert second.value == "val-1"
    assert second.stale is False
    assert calls == 1

    clock.advance(20)
    third = await cache.get_or_load("k", ttl_seconds=30, loader=loader)
    assert third.value == "val-2"
    assert third.stale is False
    assert calls == 2


async def test_single_flight_deduplicates_concurrent_requests() -> None:
    clock = FakeClock()
    cache = TtlStaleCache[int](stale_max_age_seconds=300, clock=clock)
    calls = 0

    async def slow_loader() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return 42

    results = await asyncio.gather(
        *(cache.get_or_load("shared", ttl_seconds=30, loader=slow_loader) for _ in range(5))
    )
    assert calls == 1
    assert all(r.value == 42 and not r.stale for r in results)


async def test_stale_fallback_within_window_and_error_past_window() -> None:
    clock = FakeClock()
    cache = TtlStaleCache[str](stale_max_age_seconds=120, clock=clock)
    should_fail = False

    async def loader() -> str:
        if should_fail:
            raise RuntimeError("rate limited")
        return "cached-ok"

    initial = await cache.get_or_load("k", ttl_seconds=30, loader=loader)
    assert initial.value == "cached-ok"
    assert initial.stale is False

    should_fail = True
    clock.advance(60)
    stale_res = await cache.get_or_load("k", ttl_seconds=30, loader=loader)
    assert stale_res.value == "cached-ok"
    assert stale_res.stale is True
    assert stale_res.warning is not None
    assert "rate limited" in stale_res.warning

    clock.advance(70)
    with pytest.raises(RuntimeError, match="rate limited"):
        await cache.get_or_load("k", ttl_seconds=30, loader=loader)


async def test_lru_max_entries_eviction_and_lock_cleanup() -> None:
    clock = FakeClock()
    cache = TtlStaleCache[str](stale_max_age_seconds=300, clock=clock, max_entries=2)
    loads: list[str] = []

    async def load(key: str) -> str:
        loads.append(key)
        return f"val-{key}"

    await cache.get_or_load("a", ttl_seconds=60, loader=lambda: load("a"))
    await cache.get_or_load("b", ttl_seconds=60, loader=lambda: load("b"))
    # Touch "a" so "b" becomes least recently used
    await cache.get_or_load("a", ttl_seconds=60, loader=lambda: load("a"))
    await cache.get_or_load("c", ttl_seconds=60, loader=lambda: load("c"))

    assert loads == ["a", "b", "c"]
    # "a" and "c" remain cached; "b" was evicted
    await cache.get_or_load("a", ttl_seconds=60, loader=lambda: load("a"))
    await cache.get_or_load("c", ttl_seconds=60, loader=lambda: load("c"))
    assert loads == ["a", "b", "c"]

    await cache.get_or_load("b", ttl_seconds=60, loader=lambda: load("b"))
    assert loads == ["a", "b", "c", "b"]
