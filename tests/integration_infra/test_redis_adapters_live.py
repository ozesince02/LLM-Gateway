"""Redis-backed adapter behavior against a *real* Redis (the fixed-window
counting itself) and against a *genuinely unreachable* Redis (the fail-open/
fail-closed split from docs/decisions.md ADR-012) — the fake-Redis unit tests
in tests/unit/test_redis_adapters.py cover the same logic against a
controllable double; this suite exists to prove the real `redis.asyncio`
client's error types are actually what the adapters' `except` clauses
expect."""

from __future__ import annotations

import pytest
import redis.asyncio as redis

from prism.domain.entities import RateLimit, SemanticCacheConfig, VirtualKey
from prism.infrastructure.cache.budget import RedisBudgetAdapter
from prism.infrastructure.cache.circuit_breaker import CircuitBreaker
from prism.infrastructure.cache.rate_limiter import RedisRateLimiterAdapter

pytestmark = pytest.mark.integration_infra

# Nothing listens here — used to exercise the "Redis is genuinely
# unreachable" path with a short, deterministic connect timeout rather than
# waiting out a real dead-provider-style hang.
_UNREACHABLE_REDIS_URL = "redis://localhost:6399/0"


def _virtual_key(**overrides) -> VirtualKey:
    defaults = dict(
        virtual_key="live-test-key",
        team="test",
        monthly_budget_usd=1.0,
        rate_limit=RateLimit(requests_per_minute=5),
        model_allowlist=("fast",),
        semantic_cache=SemanticCacheConfig(enabled=False),
    )
    defaults.update(overrides)
    return VirtualKey(**defaults)


async def test_rate_limiter_admits_exactly_the_limit_then_rejects(redis_client):
    adapter = RedisRateLimiterAdapter(redis_client, CircuitBreaker())
    virtual_key = _virtual_key(virtual_key="live-ratelimit-test-key")  # limit = 5/min

    results = [await adapter.admit(virtual_key) for _ in range(7)]

    assert results == [True, True, True, True, True, False, False]


async def test_budget_admits_then_rejects_after_real_redis_spend_recorded(redis_client):
    adapter = RedisBudgetAdapter(redis_client, CircuitBreaker())
    virtual_key = _virtual_key(virtual_key="live-budget-test-key", monthly_budget_usd=0.02)

    from prism.domain.value_objects import Cost

    assert await adapter.has_budget_remaining(virtual_key) is True
    await adapter.record_spend(virtual_key, Cost(usd=0.02))
    assert await adapter.has_budget_remaining(virtual_key) is False


async def test_rate_limiter_fails_open_against_unreachable_redis():
    client = redis.from_url(
        _UNREACHABLE_REDIS_URL, decode_responses=True, socket_connect_timeout=1
    )
    adapter = RedisRateLimiterAdapter(client, CircuitBreaker(failure_threshold=1))

    assert await adapter.admit(_virtual_key()) is True  # fail open

    await client.aclose()


async def test_budget_fails_closed_against_unreachable_redis():
    client = redis.from_url(
        _UNREACHABLE_REDIS_URL, decode_responses=True, socket_connect_timeout=1
    )
    adapter = RedisBudgetAdapter(client, CircuitBreaker(failure_threshold=1))

    assert await adapter.has_budget_remaining(_virtual_key()) is False  # fail closed

    await client.aclose()
