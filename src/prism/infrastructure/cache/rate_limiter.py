"""Redis-backed `RateLimiterPort`: fixed-window request counting (ADR-003 —
precision corrected from "sliding" to "fixed" window).

`INCR` is atomic on its own; `EXPIRE` is only set on the first increment of
each window, so a crash between the two just risks a key without a TTL (a
minor Redis-memory leak, not a counting race) — the exact two-call shape
ADR-003 documents, not a Lua script.

Fails *open* on a Redis outage (ADR-012).

The breaker wraps *only* the Redis calls (`_increment`), not the comparison
against `requests_per_minute` — kept outside the try/except so a bug in that
comparison can't look, to the breaker, indistinguishable from Redis being
down and count against the *shared* breaker's failure threshold (ADR-017).
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as redis

from prism.domain.entities import VirtualKey
from prism.infrastructure.cache.circuit_breaker import CircuitBreaker, CircuitOpenError
from prism.observability.metrics import REDIS_UNAVAILABLE_TOTAL

logger = logging.getLogger(__name__)

_WINDOW_SECONDS = 60


class RedisRateLimiterAdapter:
    def __init__(self, redis_client: redis.Redis, breaker: CircuitBreaker):
        self._redis = redis_client
        self._breaker = breaker

    async def admit(self, virtual_key: VirtualKey) -> bool:
        window = int(time.time() // _WINDOW_SECONDS)
        key = f"prism:ratelimit:{virtual_key.virtual_key}:{window}"

        async def _increment() -> int:
            count = await self._redis.incr(key)
            if count == 1:
                await self._redis.expire(key, _WINDOW_SECONDS)
            return count

        try:
            count = await self._breaker.call(_increment)
        except (CircuitOpenError, redis.RedisError, OSError) as exc:
            logger.warning(
                "rate_limiter_redis_unavailable key=%s err=%s", virtual_key.virtual_key, exc
            )
            REDIS_UNAVAILABLE_TOTAL.labels(check="rate_limit").inc()
            return True  # fail open (ADR-012)

        return count <= virtual_key.rate_limit.requests_per_minute
