"""Proves the circuit breaker's *full* outage-and-recovery cycle against a
real Redis — not just the fail-policy-only behavior against a permanently
unreachable address already covered in test_redis_adapters_live.py. This was
finding #5 from the Milestone 2 review: nothing previously proved the
breaker actually lets real enforcement resume after Redis comes back, as
opposed to staying stuck fail-open forever.

Stops and restarts the real `redis` service from docker-compose.yml mid-test
via `docker compose stop`/`start`. Always restarts it in a `finally` block,
so this test can never leave Redis down for whatever runs after it — and
never asserts on how many requests Redis "remembers" across the restart
(that depends on Redis's own default RDB snapshot timing, which this test
has no business depending on); it only asserts the two things that actually
matter: fail-open during the outage, and real enforcement resumed after.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path

import pytest
import redis.asyncio as redis

from prism.domain.entities import RateLimit, SemanticCacheConfig, VirtualKey
from prism.infrastructure.cache.circuit_breaker import CircuitBreaker
from prism.infrastructure.cache.rate_limiter import RedisRateLimiterAdapter

pytestmark = pytest.mark.integration_infra

REPO_ROOT = Path(__file__).resolve().parents[2]
_RESET_TIMEOUT_S = 2.0


def _virtual_key(**overrides) -> VirtualKey:
    defaults = dict(
        virtual_key="recovery-test-key",
        team="test",
        monthly_budget_usd=1000.0,
        rate_limit=RateLimit(requests_per_minute=3),
        model_allowlist=("fast",),
        semantic_cache=SemanticCacheConfig(enabled=False),
    )
    defaults.update(overrides)
    return VirtualKey(**defaults)


def _compose(*args: str) -> None:
    subprocess.run(["docker", "compose", *args], cwd=REPO_ROOT, check=True, capture_output=True)


async def _wait_until_reachable(client: redis.Redis, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            await client.ping()
            return
        except Exception as exc:  # noqa: BLE001 - genuinely any error means "not up yet"
            last_error = exc
            await asyncio.sleep(0.3)
    raise RuntimeError(f"redis did not become reachable again in time: {last_error}")


async def test_rate_limiter_fails_open_during_outage_then_really_enforces_after_recovery():
    client = redis.from_url(
        "redis://localhost:6379/0", decode_responses=True, socket_connect_timeout=1
    )
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=_RESET_TIMEOUT_S)
    adapter = RedisRateLimiterAdapter(client, breaker)
    limit = 3
    virtual_key = _virtual_key(rate_limit=RateLimit(requests_per_minute=limit))

    try:
        # Healthy baseline, before touching anything: real enforcement works
        # against a genuinely running Redis.
        assert await adapter.admit(virtual_key) is True

        _compose("stop", "redis")

        # During the outage: fails open regardless of the configured limit —
        # proven by admitting more requests than `limit` allows.
        outage_results = [await adapter.admit(virtual_key) for _ in range(limit + 3)]
        assert all(outage_results), "rate limiter did not fail open during the outage"

        _compose("start", "redis")
        await _wait_until_reachable(client)
        # Let the breaker's reset timeout elapse so the next call is treated
        # as a half-open recovery probe, not short-circuited.
        time.sleep(_RESET_TIMEOUT_S + 0.5)

        # Recovery: send enough requests to guarantee exceeding the limit
        # regardless of whatever count Redis happened to retain across the
        # restart — at least one must now be rejected, or the breaker never
        # actually let real enforcement resume.
        recovery_results = [await adapter.admit(virtual_key) for _ in range(limit + 5)]
        assert False in recovery_results, (
            "rate limiter never rejected after recovery — enforcement did not resume"
        )
    finally:
        _compose("start", "redis")
        await client.aclose()
