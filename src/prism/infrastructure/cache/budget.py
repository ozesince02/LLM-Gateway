"""Redis-backed `BudgetPort`: a per-key-per-month spend counter used purely
as a fast pre-admission check (docs/decisions.md ADR-002/ADR-003). Postgres
(`PostgresAccountingRepository`) remains the durable source of truth — this
is advisory/fast-path only.

Fails *closed* on a Redis outage (docs/decisions.md ADR-012): over-admitting
here costs real, only-partially-reversible spend, unlike the rate limiter.

`has_budget_remaining`'s breaker wraps only the Redis `GET` (`_read`), not
the comparison against `monthly_budget_usd` — same reasoning as
`RedisRateLimiterAdapter` (docs/decisions.md ADR-017): a bug in the
comparison must not be mistaken for "Redis is down" and count against the
*shared* breaker, which would wrongly degrade the rate limiter too.
"""

from __future__ import annotations

import logging

import redis.asyncio as redis

from prism.domain.entities import VirtualKey
from prism.domain.value_objects import Cost
from prism.infrastructure.cache.circuit_breaker import CircuitBreaker, CircuitOpenError
from prism.infrastructure.db.repositories import current_period
from prism.observability.metrics import REDIS_UNAVAILABLE_TOTAL

logger = logging.getLogger(__name__)

# Auto-expire budget counters well after any calendar month can still be
# "current" (~40 days) so stale months don't accumulate in Redis forever —
# the key name already encodes the period, so an expired key just reads back
# as "no spend yet this period", which is correct for a new month anyway.
_KEY_TTL_SECONDS = 40 * 24 * 60 * 60


def _budget_key(virtual_key: str, period: str) -> str:
    return f"prism:budget:{virtual_key}:{period}"


class RedisBudgetAdapter:
    def __init__(self, redis_client: redis.Redis, breaker: CircuitBreaker):
        self._redis = redis_client
        self._breaker = breaker

    async def has_budget_remaining(self, virtual_key: VirtualKey) -> bool:
        key = _budget_key(virtual_key.virtual_key, current_period())

        async def _read() -> str | None:
            return await self._redis.get(key)

        try:
            spent = await self._breaker.call(_read)
        except (CircuitOpenError, redis.RedisError, OSError) as exc:
            logger.warning(
                "budget_check_redis_unavailable key=%s err=%s", virtual_key.virtual_key, exc
            )
            REDIS_UNAVAILABLE_TOTAL.labels(check="budget").inc()
            return False  # fail closed (ADR-012)

        spent_usd = float(spent) if spent is not None else 0.0
        return spent_usd < virtual_key.monthly_budget_usd

    async def record_spend(self, virtual_key: VirtualKey, cost: Cost) -> None:
        key = _budget_key(virtual_key.virtual_key, current_period())

        async def _op() -> None:
            await self._redis.incrbyfloat(key, cost.usd)
            await self._redis.expire(key, _KEY_TTL_SECONDS)

        try:
            await self._breaker.call(_op)
        except (CircuitOpenError, redis.RedisError, OSError) as exc:
            # Best-effort sync only — Postgres (already written before this
            # call; see ChatCompletionUseCase.execute) is the source of
            # truth. A missed sync self-heals on the next warm-start pass at
            # startup, or undercounts the fast-path check until then, which
            # is the safe direction: it can only make admission too
            # permissive, never wrongly reject a request that should have
            # been allowed.
            logger.warning(
                "budget_record_spend_redis_unavailable key=%s err=%s",
                virtual_key.virtual_key,
                exc,
            )
            REDIS_UNAVAILABLE_TOTAL.labels(check="budget").inc()

    async def set_current_spend(self, virtual_key: str, spent_usd: float) -> None:
        """Warms the fast-path counter from Postgres's durable value at
        startup (docs/decisions.md ADR-015). Not part of `BudgetPort` —
        called directly by the lifespan handler, not by the use case."""
        key = _budget_key(virtual_key, current_period())
        await self._redis.set(key, spent_usd, ex=_KEY_TTL_SECONDS)
