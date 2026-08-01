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
    "Latency of non-streaming calls to upstream providers",
    ["provider", "model"],
)

UPSTREAM_STREAM_DURATION_SECONDS = Histogram(
    "prism_upstream_stream_duration_seconds",
    "Duration of an entire streaming session with an upstream provider, from "
    "the initial request to the stream ending (clean or failed) — a "
    "deliberately separate histogram from prism_upstream_duration_seconds: a "
    "full stream can legitimately take many seconds while still healthy, "
    "which would skew a shared histogram's percentiles.",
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
    "Postgres (ADR-013)",
    ["reason"],
)

REDIS_UNAVAILABLE_TOTAL = Counter(
    "prism_redis_unavailable_total",
    "Redis-backed checks that fell back to their fail-open/fail-closed "
    "policy because the circuit breaker was open or Redis errored (ADR-012)",
    ["check"],
)

FALLBACK_TOTAL = Counter(
    "prism_fallback_total",
    "Requests ultimately served by a fallback provider instead of the "
    "alias's primary — recorded here in api/, not application/, so the use "
    "case that decides retry/failover (ADR-018) stays free of metrics I/O "
    "(ADR-007)",
    ["provider"],
)

ACCOUNTING_WRITE_FAILURES_TOTAL = Counter(
    "prism_accounting_write_failures_total",
    "Postgres accounting writes (usage + request log) that failed after a "
    "completed provider call — the caller still gets their response "
    "(ADR-016); this counter makes that silent degradation observable",
    ["path"],
)

CACHE_LOOKUPS_TOTAL = Counter(
    "prism_cache_lookups_total",
    "Semantic cache lookups for a key with caching enabled, by outcome "
    "(ADR-021) — recorded in api/, not application/, same reasoning as "
    "prism_fallback_total (ADR-007)",
    ["result"],  # "hit" | "miss"
)

AUTO_ROUTE_DECISIONS_TOTAL = Counter(
    "prism_auto_route_decisions_total",
    "`auto` alias classification outcomes, by resolved tier (ADR-022) — "
    "same api/-layer recording convention as "
    "prism_fallback_total/prism_cache_lookups_total.",
    ["alias"],  # "fast" | "smart"
)

EMBEDDING_DURATION_SECONDS = Histogram(
    "prism_embedding_duration_seconds",
    "Latency of local embedding-model inference (ADR-001) — the one "
    "CPU-bound piece of this gateway, offloaded to a thread pool but still "
    "worth watching for regressions.",
)

CACHE_LOOKUP_FAILURES_TOTAL = Counter(
    "prism_cache_lookup_failures_total",
    "Semantic cache lookups (embedding the prompt + fetching Postgres "
    "candidates) that raised instead of completing — the request still "
    "proceeds as an ordinary cache miss rather than failing outright "
    "(ADR-024).",
)

CACHE_WRITE_FAILURES_TOTAL = Counter(
    "prism_cache_write_failures_total",
    "Postgres cache writes (a new entry, or a hit_count increment) that "
    "failed after a completed request — best-effort, never raised back to "
    "the caller (ADR-020), same 'adapter owns its own I/O failures' pattern "
    "as ADR-016's AccountingPort.",
    ["path"],  # "store" | "record_hit"
)

ADMIN_API_REQUESTS_TOTAL = Counter(
    "prism_admin_api_requests_total",
    "Requests to the read-only admin/dashboard reporting endpoints "
    "(ADR-025), by logical endpoint name.",
    ["endpoint"],
)

ACCOUNT_REGISTRATIONS_TOTAL = Counter(
    "prism_account_registrations_total",
    "Self-service account registrations completed (ADR-026), by outcome.",
    ["outcome"],  # "created" | "duplicate_email"
)

VIRTUAL_KEY_CREATED_TOTAL = Counter(
    "prism_virtual_key_created_total",
    "Virtual keys created at runtime (ADR-026) — distinct from the four "
    "keys upserted from data/seed_keys.json at startup.",
    ["source"],  # "registration" | "dashboard" | "rotate"
)
