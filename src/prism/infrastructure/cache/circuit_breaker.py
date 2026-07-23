"""A small async-safe circuit breaker guarding calls to Redis
(docs/decisions.md ADR-012). Process-local state is correct here — it tracks
*this gateway instance's* observed Redis connectivity, not distributed
consensus, and doesn't need to be shared across instances or survive a
restart.

States:
    CLOSED    - normal operation, calls go through.
    OPEN      - Redis is considered down; calls short-circuit immediately
                (raise CircuitOpenError without touching Redis at all) until
                `reset_timeout_s` has elapsed. This is what actually
                satisfies "never hang a client" for the admission path —
                without it, every request during an outage would pay a full
                connection/read timeout before falling back.
    HALF_OPEN - exactly one probe call is allowed through; success closes
                the circuit, failure re-opens it. Limiting to a single probe
                (via `_probe_in_flight`) avoids a thundering herd of queued
                requests all hitting a just-recovering Redis at once.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import TypeVar

T = TypeVar("T")


class CircuitOpenError(Exception):
    """Raised instead of attempting a call while the breaker is open. The
    breaker only decides whether to attempt the underlying call; the caller
    (a Redis adapter) decides the fallback behavior — fail open or fail
    closed, per ADR-012."""


class _State(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(self, failure_threshold: int = 5, reset_timeout_s: float = 10.0):
        self._failure_threshold = failure_threshold
        self._reset_timeout_s = reset_timeout_s
        self._state = _State.CLOSED
        self._failure_count = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False
        self._lock = asyncio.Lock()

    async def call(self, fn: Callable[[], Awaitable[T]]) -> T:
        async with self._lock:
            if self._state is _State.OPEN:
                if self._opened_at is not None and (
                    time.monotonic() - self._opened_at >= self._reset_timeout_s
                ):
                    self._state = _State.HALF_OPEN
                    self._probe_in_flight = True
                else:
                    raise CircuitOpenError("circuit is open")
            elif self._state is _State.HALF_OPEN:
                if self._probe_in_flight:
                    raise CircuitOpenError("circuit is half-open; a probe is already in flight")
                self._probe_in_flight = True

        try:
            result = await fn()
        except Exception:
            await self._record_failure()
            raise
        else:
            await self._record_success()
            return result

    async def _record_failure(self) -> None:
        async with self._lock:
            self._failure_count += 1
            self._probe_in_flight = False
            if self._state is _State.HALF_OPEN or self._failure_count >= self._failure_threshold:
                self._state = _State.OPEN
                self._opened_at = time.monotonic()

    async def _record_success(self) -> None:
        async with self._lock:
            self._failure_count = 0
            self._probe_in_flight = False
            self._state = _State.CLOSED
            self._opened_at = None
