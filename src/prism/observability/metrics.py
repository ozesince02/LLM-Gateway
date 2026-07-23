"""Prometheus metrics. A small, cross-cutting module sitting outside the four
main layers (domain/application/infrastructure/api) — both the api middleware
and the infrastructure provider adapter record to it, and neither should have
to import through the other to do so.

Scraped via GET /metrics (see prism.api.routers.metrics).
"""

from __future__ import annotations

from prometheus_client import Counter, Histogram

REQUESTS_TOTAL = Counter(
    "prism_requests_total",
    "Total gateway requests handled",
    ["route", "method", "status"],
)

REQUEST_DURATION_SECONDS = Histogram(
    "prism_request_duration_seconds",
    "End-to-end gateway request latency",
    ["route"],
)

UPSTREAM_DURATION_SECONDS = Histogram(
    "prism_upstream_duration_seconds",
    "Latency of calls to upstream providers",
    ["provider", "model"],
)

UPSTREAM_ERRORS_TOTAL = Counter(
    "prism_upstream_errors_total",
    "Upstream provider call failures",
    ["provider"],
)

REJECTIONS_TOTAL = Counter(
    "prism_rejections_total",
    "Requests rejected at the edge before reaching routing/cache/provider — "
    "observed here and in structured logs, deliberately not written to "
    "Postgres (docs/decisions.md ADR-013)",
    ["reason"],
)

REDIS_UNAVAILABLE_TOTAL = Counter(
    "prism_redis_unavailable_total",
    "Redis-backed checks that fell back to their fail-open/fail-closed "
    "policy because the circuit breaker was open or Redis errored "
    "(docs/decisions.md ADR-012)",
    ["check"],
)

ACCOUNTING_WRITE_FAILURES_TOTAL = Counter(
    "prism_accounting_write_failures_total",
    "Postgres accounting writes (usage + request log) that failed after a "
    "completed provider call — the caller still gets their response "
    "(docs/decisions.md ADR-016); this counter is what makes that silent "
    "degradation actually observable instead of invisible",
    ["path"],
)
