# Prism Data Model

This is a language-agnostic data model. You may use SQL, NoSQL, document stores, or a mix (for example Redis for counters plus PostgreSQL for logs), as long as you preserve the core entities and the correctness guarantees.

## Source Data Files

- `data/model_pricing.json`
- `data/seed_keys.json`
- `data/gateway_config.sample.json`
- `data/sample_requests.jsonl` (test inputs only — not entities to store)
- `data/routing_eval.jsonl` (labeled router test cases — for evaluation only; do not use the labels inside your routing logic)

These files are the canonical seed data. `gateway_config.sample.json` shows one reasonable shape for provider/alias configuration; you may restructure it, but keep the provider names, model names, alias names, and seed key values, because the demo flow and scripts reference them.

## Entities

### Virtual Key (Tenant)

Required fields:

- `virtual_key`
- `team`
- `monthly_budget_usd`
- `rate_limit.requests_per_minute`
- `model_allowlist`
- `semantic_cache.enabled`
- `semantic_cache.similarity_threshold` (when enabled)
- `status` (active/disabled)
- `created_at`

Good To Have fields:

- `rate_limit.tokens_per_minute`
- guardrail configuration
- `account_id` (nullable FK to Account, below) — added in Milestone 5's self-service expansion
  (`docs/decisions.md` ADR-026). `NULL` for all four seeded demo tenants (admin-provisioned, not
  self-registered); set for keys created via `/register` or `/dashboard/keys`.

### Account

Added in Milestone 5's self-service expansion (`docs/decisions.md` ADR-026) — not part of the
original Must Have data model. Represents one self-registered dashboard user, distinct from a
Virtual Key: one Account owns zero or more Virtual Keys directly (no organization/team layer above
that).

Required fields:

- `id`
- `email` (unique)
- `password_hash` (bcrypt; never the plaintext password)
- `created_at`

The four seeded demo tenants have no corresponding Account row and cannot log in — they authenticate
on the data plane exactly as before, via their bearer `virtual_key` only.

### Provider

Required fields:

- `name`
- `base_url`
- `api_key`

Provider API keys are gateway secrets. They must never appear in responses, logs, or client-visible errors.

### Model Alias

Required fields:

- `alias`
- `primary` (provider model)
- `fallbacks` (ordered list)

### Model Price

Required fields:

- `model`
- `input_per_1m`
- `output_per_1m`

### Request Log Entry

**Scope (see `docs/decisions.md` ADR-013): Postgres stores completed transactions only** — requests that were admitted past every edge-tier check and actually reached routing/cache/provider. That's `status` ∈ `{ok, cache_hit, upstream_error}`. Requests rejected at the edge (`rejected_auth`, `rejected_allowlist`, `rejected_rate_limit`, `rejected_budget`) are deliberately **not** written here — see §DDoS Hazard of Per-Rejection Writes below.

Required fields (for the statuses actually persisted):

- `request_id`
- `virtual_key`
- `requested_model` (alias or model as sent by the caller)
- `resolved_provider` and `resolved_model` (null for cache hits)
- `status` (`ok`, `cache_hit`, `upstream_error`)
- `prompt_tokens`, `completion_tokens`
- `cost_usd`
- `cache` (`hit`/`miss`)
- `fallback` (boolean)
- `route_reason` (nullable; for `auto` requests: the chosen tier and why)
- `retries` (count)
- `latency_ms`
- `created_at`

This is the minimal trace needed to debug AI traffic. Full prompt/response body logging is a deliberate design decision — if you store bodies, document retention and privacy implications.

#### Rejections: metrics and logs, not rows

Auth failure, allowlist rejection, rate-limit, and budget-exhaustion rejections are observed via Prometheus counters (`prism_rejections_total{reason=...}`, scraped at `/metrics`) and the existing structured stdout request-logging middleware (one key=value line per rejection, correlated by `request_id`) — not via a Postgres row. `GET /admin/logs` therefore does not return a historical, queryable record of individual rejections; it returns completed transactions only. A future milestone needing durable, queryable rejection history should add an aggregate rollup (counts by key/reason/time-bucket, written on a timer) rather than reverting to per-rejection rows.

#### DDoS Hazard of Per-Rejection Writes

Auth/allowlist/rate-limit/budget checks exist specifically to be *cheap to reject on* — that's what makes a rate limiter a rate limiter. If every rejection also costs a durable Postgres write, the check meant to protect the gateway from abuse becomes the thing an attacker targets to generate expensive writes for free: a burst of requests with invalid keys costs the sender nothing per request and would cost the gateway one `INSERT` each, with no rate limit protecting the write path itself (that's the very thing being checked, and by definition hasn't run yet for an auth rejection). Keeping rejections in Redis/metrics/stdout only keeps the cost of bad traffic where it belongs — an in-memory counter increment — instead of moving it onto the one dependency that's actually expensive to hammer.

### Usage Record

Spend and token aggregates per key per month (or a scheme of your choice) used for budget checks and the usage API.

Correctness requirements:

- Budget enforcement reads must be cheap (do not scan all logs on every request).
- Increments must be atomic — two concurrent requests must both be counted.
- Decide and document whether a request that is admitted concurrently with another may slightly overshoot the budget, and by how much.
- Streaming complicates admission: the final cost is unknown when the request is admitted. Admitting a stream when budget remains at the start — and letting in-flight streams overshoot the budget by their own final cost — is acceptable if documented.

### Cache Entry

Required fields:

- `virtual_key` (cache is scoped per key)
- `model` (or alias) the entry was created under
- prompt representation (embedding vector, or your documented substitute's representation)
- the stored response payload
- `created_at`
- `hit_count`

Good To Have fields:

- `ttl` / `expires_at`

## Relationships

- Many request log entries belong to one virtual key.
- Usage records aggregate request log entries per key.
- Cache entries belong to one virtual key.
- Aliases reference models that must exist in the price table; fallbacks reference models served by registered providers.
- One Account owns zero or more Virtual Keys (`virtual_keys.account_id`, nullable). Seeded demo
  tenants have no owning Account.

## Storage Expectations

- Keys, logs, and usage survive a gateway restart. Implemented as: `seed_keys.json` stays the source of truth, idempotently upserted into a Postgres `virtual_keys` table at startup (`docs/decisions.md`: Virtual Key Storage decision) — this is what gives `usage_records`/`request_log` real foreign keys instead of an unenforced string column.
- Rate-limit state may be in memory for Must Have (single instance), but must be race-safe: token bucket, sliding window with atomic operations, or equivalent — not read-then-write. Implemented as: Redis, fixed-window `INCR`+`EXPIRE` (`docs/decisions.md` ADR-003) — race-safe via Redis's own atomicity, not via any locking in the gateway process.
- The cache store choice is yours (same database, a dedicated table, or an in-memory store with persistence); document eviction behavior.
