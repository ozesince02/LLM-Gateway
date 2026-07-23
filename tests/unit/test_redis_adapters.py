"""Unit tests for the Redis-backed RateLimiterPort/BudgetPort adapters —
verifies the fail-open vs fail-closed split from docs/decisions.md ADR-012
using a fake Redis client (raises `redis.RedisError` on demand) and a real
`CircuitBreaker` (already covered on its own in test_circuit_breaker.py), not
a live Redis.
"""

from __future__ import annotations

import redis

from prism.domain.entities import RateLimit, SemanticCacheConfig, VirtualKey
from prism.domain.value_objects import Cost
from prism.infrastructure.cache.budget import RedisBudgetAdapter
from prism.infrastructure.cache.circuit_breaker import CircuitBreaker
from prism.infrastructure.cache.rate_limiter import RedisRateLimiterAdapter


class FakeRedis:
    """Minimal stand-in for `redis.asyncio.Redis`'s async methods used by the
    adapters. `fail=True` makes every call raise `redis.RedisError`,
    simulating Redis being unreachable."""

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.store: dict[str, str] = {}

    async def incr(self, key: str) -> int:
        if self.fail:
            raise redis.RedisError("redis down")
        self.store[key] = str(int(self.store.get(key, "0")) + 1)
        return int(self.store[key])

    async def expire(self, key: str, seconds: int) -> None:
        if self.fail:
            raise redis.RedisError("redis down")

    async def get(self, key: str) -> str | None:
        if self.fail:
            raise redis.RedisError("redis down")
        return self.store.get(key)

    async def incrbyfloat(self, key: str, amount: float) -> float:
        if self.fail:
            raise redis.RedisError("redis down")
        current = float(self.store.get(key, "0")) + amount
        self.store[key] = str(current)
        return current

    async def set(self, key: str, value: object, ex: int | None = None) -> None:
        if self.fail:
            raise redis.RedisError("redis down")
        self.store[key] = str(value)


def _virtual_key(**overrides) -> VirtualKey:
    defaults = dict(
        virtual_key="test-key",
        team="test-team",
        monthly_budget_usd=0.00001,
        rate_limit=RateLimit(requests_per_minute=2),
        model_allowlist=("fast",),
        semantic_cache=SemanticCacheConfig(enabled=False),
    )
    defaults.update(overrides)
    return VirtualKey(**defaults)


async def test_rate_limiter_admits_under_limit():
    adapter = RedisRateLimiterAdapter(FakeRedis(), CircuitBreaker())
    virtual_key = _virtual_key()  # limit = 2/min

    assert await adapter.admit(virtual_key) is True
    assert await adapter.admit(virtual_key) is True


async def test_rate_limiter_rejects_once_over_limit():
    adapter = RedisRateLimiterAdapter(FakeRedis(), CircuitBreaker())
    virtual_key = _virtual_key()  # limit = 2/min

    assert await adapter.admit(virtual_key) is True
    assert await adapter.admit(virtual_key) is True
    assert await adapter.admit(virtual_key) is False


async def test_rate_limiter_fails_open_when_redis_unavailable():
    adapter = RedisRateLimiterAdapter(FakeRedis(fail=True), CircuitBreaker(failure_threshold=1))

    assert await adapter.admit(_virtual_key()) is True


async def test_budget_admits_when_spend_under_budget():
    adapter = RedisBudgetAdapter(FakeRedis(), CircuitBreaker())
    virtual_key = _virtual_key(monthly_budget_usd=10.0)

    assert await adapter.has_budget_remaining(virtual_key) is True


async def test_budget_rejects_once_spend_reaches_budget():
    redis_client = FakeRedis()
    adapter = RedisBudgetAdapter(redis_client, CircuitBreaker())
    virtual_key = _virtual_key(monthly_budget_usd=0.00001)

    assert await adapter.has_budget_remaining(virtual_key) is True

    await adapter.record_spend(virtual_key, Cost(usd=0.00002))

    assert await adapter.has_budget_remaining(virtual_key) is False


async def test_budget_fails_closed_when_redis_unavailable():
    adapter = RedisBudgetAdapter(FakeRedis(fail=True), CircuitBreaker(failure_threshold=1))

    assert await adapter.has_budget_remaining(_virtual_key()) is False


async def test_budget_record_spend_is_best_effort_and_does_not_raise_when_redis_down():
    adapter = RedisBudgetAdapter(FakeRedis(fail=True), CircuitBreaker(failure_threshold=1))

    # Must not raise — Postgres already has the durable write by the time
    # this best-effort Redis sync runs (see ChatCompletionUseCase.execute).
    await adapter.record_spend(_virtual_key(), Cost(usd=0.01))
