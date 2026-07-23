"""Proves `PostgresAccountingRepository`'s actual safety net: a Postgres
failure must never propagate out of `record_success`/`record_upstream_error`
(docs/decisions.md ADR-016) — the caller already has a real answer (or a real
upstream failure) to hand back by the time either is called, and a database
hiccup on the accounting write is not a reason to throw that away.

Uses a fake session factory that always fails to open a session, rather than
a real Postgres — this is a pure control-flow guarantee, not something that
needs a live database to verify.
"""

from __future__ import annotations

import logging

from prism.domain.entities import RateLimit, RequestLogEntry, SemanticCacheConfig, VirtualKey
from prism.domain.value_objects import Cost, Usage
from prism.infrastructure.db.repositories import PostgresAccountingRepository
from prism.observability.metrics import ACCOUNTING_WRITE_FAILURES_TOTAL


class _AlwaysFailsSessionFactory:
    """Stands in for `async_sessionmaker`: calling it returns something that
    raises the moment it's used as an async context manager, simulating
    "Postgres is unreachable" without needing a real database."""

    def __call__(self):
        return self

    async def __aenter__(self):
        raise RuntimeError("simulated: postgres unreachable")

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _virtual_key() -> VirtualKey:
    return VirtualKey(
        virtual_key="test-key",
        team="test-team",
        monthly_budget_usd=50.0,
        rate_limit=RateLimit(requests_per_minute=60),
        model_allowlist=("fast",),
        semantic_cache=SemanticCacheConfig(enabled=False),
    )


def _entry(**overrides) -> RequestLogEntry:
    defaults = dict(
        request_id="req_test123",
        virtual_key="test-key",
        requested_model="fast",
        status="ok",
        prompt_tokens=5,
        completion_tokens=3,
        cost_usd=0.001,
        cache="miss",
        fallback=False,
        latency_ms=12.3,
        resolved_provider="alpha",
        resolved_model="alpha-small",
    )
    defaults.update(overrides)
    return RequestLogEntry(**defaults)


def _metric_value(path: str) -> float:
    return ACCOUNTING_WRITE_FAILURES_TOTAL.labels(path=path)._value.get()


async def test_record_success_does_not_raise_when_postgres_is_unreachable(caplog):
    repo = PostgresAccountingRepository(_AlwaysFailsSessionFactory())
    before = _metric_value("success")

    with caplog.at_level(logging.ERROR):
        # Must not raise — this is the entire point of the fix.
        await repo.record_success(
            _virtual_key(),
            Cost(usd=0.01),
            Usage(prompt_tokens=5, completion_tokens=3, total_tokens=8),
            _entry(),
            cache_hit=False,
        )

    assert _metric_value("success") == before + 1
    assert any("accounting_write_failed" in r.message for r in caplog.records)


async def test_record_upstream_error_does_not_raise_when_postgres_is_unreachable(caplog):
    repo = PostgresAccountingRepository(_AlwaysFailsSessionFactory())
    before = _metric_value("upstream_error")

    with caplog.at_level(logging.ERROR):
        await repo.record_upstream_error(_entry(status="upstream_error", cost_usd=0.0))

    assert _metric_value("upstream_error") == before + 1
    assert any("accounting_write_failed" in r.message for r in caplog.records)
