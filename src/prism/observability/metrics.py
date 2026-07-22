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
