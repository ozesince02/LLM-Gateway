"""State-machine tests for CircuitBreaker (docs/decisions.md ADR-012) —
pure asyncio, no Redis, no real network. Uses small reset timeouts and real
`asyncio.sleep` rather than mocking the clock, since the delays involved are
small enough (tens of milliseconds) to keep the suite fast."""

from __future__ import annotations

import asyncio

import pytest

from prism.infrastructure.cache.circuit_breaker import CircuitBreaker, CircuitOpenError


async def _ok() -> str:
    return "ok"


async def _boom() -> str:
    raise RuntimeError("boom")


async def test_closed_circuit_calls_through_on_success():
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout_s=1.0)
    assert await breaker.call(_ok) == "ok"


async def test_failures_below_threshold_stay_closed():
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout_s=1.0)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await breaker.call(_boom)
    # Third call still attempts the real function (still closed), not a
    # CircuitOpenError.
    with pytest.raises(RuntimeError):
        await breaker.call(_boom)


async def test_reaching_failure_threshold_opens_the_circuit():
    breaker = CircuitBreaker(failure_threshold=2, reset_timeout_s=10.0)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await breaker.call(_boom)

    calls = 0

    async def _tracked() -> str:
        nonlocal calls
        calls += 1
        return "ok"

    with pytest.raises(CircuitOpenError):
        await breaker.call(_tracked)
    assert calls == 0  # short-circuited — the wrapped function never ran


async def test_open_circuit_transitions_to_half_open_after_timeout():
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=0.05)
    with pytest.raises(RuntimeError):
        await breaker.call(_boom)

    # Still open immediately after.
    with pytest.raises(CircuitOpenError):
        await breaker.call(_ok)

    await asyncio.sleep(0.08)

    # Reset timeout elapsed: the next call is let through as a probe.
    assert await breaker.call(_ok) == "ok"


async def test_successful_probe_closes_the_circuit():
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=0.05)
    with pytest.raises(RuntimeError):
        await breaker.call(_boom)
    await asyncio.sleep(0.08)

    assert await breaker.call(_ok) == "ok"  # the probe succeeds

    # Circuit is closed again: many calls in a row, no CircuitOpenError.
    for _ in range(5):
        assert await breaker.call(_ok) == "ok"


async def test_failed_probe_reopens_the_circuit():
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=0.05)
    with pytest.raises(RuntimeError):
        await breaker.call(_boom)
    await asyncio.sleep(0.08)

    with pytest.raises(RuntimeError):
        await breaker.call(_boom)  # the probe itself fails

    # Back to open immediately — no second chance without another wait.
    with pytest.raises(CircuitOpenError):
        await breaker.call(_ok)


async def test_half_open_allows_only_one_probe_at_a_time():
    """The thundering-herd guard: while one probe is in flight, concurrent
    callers get CircuitOpenError immediately rather than all hitting the
    just-recovering dependency at once."""
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=0.05)
    with pytest.raises(RuntimeError):
        await breaker.call(_boom)
    await asyncio.sleep(0.08)

    probe_started = asyncio.Event()
    release_probe = asyncio.Event()

    async def _slow_probe() -> str:
        probe_started.set()
        await release_probe.wait()
        return "ok"

    probe_task = asyncio.create_task(breaker.call(_slow_probe))
    await probe_started.wait()

    with pytest.raises(CircuitOpenError):
        await breaker.call(_ok)

    release_probe.set()
    assert await probe_task == "ok"
