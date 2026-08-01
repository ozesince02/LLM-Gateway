# Prism — System Architecture

This document describes the implementation architecture, given the architectural decision records (ADRs) in `docs/decisions.md`. It complements, `docs/DATA_MODEL.md` (entities) and `docs/API_CONTRACT.md` (wire contract) — read those for field-level and endpoint-level detail.

## System Summary

Prism sits between application callers and multiple upstream model providers, exposed as one OpenAI-compatible endpoint. On every request it makes two AI-in-the-hot-path decisions the rest of the pipeline treats as ordinary control flow: **how hard is this prompt** (for `auto` routing, choosing between the `fast` and `smart` tiers) and **have we answered this before** (semantic cache match). Everything else — auth, limits, budgets, retries, failover, metering — is the deterministic infrastructure that has to be correct under concurrency around those two decisions.

## Request Flow — `POST /v1/chat/completions`

```mermaid
sequenceDiagram
    participant C as Caller
    participant API as api/ (FastAPI router + middleware)
    participant Auth as Auth + Allowlist
    participant RL as Rate Limiter (Redis)
    participant Bud as Budget Check (Redis fast-path)
    participant Rt as RoutingService (alias / auto classifier)
    participant Cache as Semantic Cache (embedding + similarity)
    participant Prov as ProviderPort (retry + failover)
    participant DB as PostgreSQL (usage, request log)

    C->>API: POST /v1/chat/completions
    API->>Auth: validate virtual key, check model_allowlist
    Auth-->>API: 401 / 403 or continue
    API->>RL: admit? (atomic INCR + EXPIRE)
    RL-->>API: 429 or continue
    API->>Bud: budget remaining? (atomic check)
    Bud-->>API: 402/429 or continue
    API->>Rt: resolve model (alias, or classify if "auto")
    Rt-->>API: target tier + primary/fallback chain + route_reason
    API->>Cache: lookup(virtual_key, prompt embedding)
    alt cache hit
        Cache-->>API: cached response
        API->>DB: write log (status=cache_hit, cost=0)
        API-->>C: response, x-prism-cache: hit
    else cache miss
        API->>Prov: call primary model (timeout + retry/backoff)
        alt primary fails / down / rate-limited
            Prov->>Prov: fail over to next in chain
        end
        Prov-->>API: response + usage (streamed or not)
        API->>Cache: store(virtual_key, embedding, response)
        API->>DB: write log + atomic usage increment
        API-->>C: response, x-prism-cache: miss, x-prism-fallback: true?
    end
```

Notes on this flow:
- **Order of checks** (auth → allowlist → rate limit → budget → route → cache → upstream) is fixed and documented so every rejection type is reachable and distinguishable, per `docs/API_CONTRACT.md` §Error Responses.
- **Streaming** follows the same flow through cache/routing/provider selection; the difference is purely in how the provider call and response are handled (SSE chunks forwarded as they arrive instead of a single JSON body), and that `x-prism-cost-usd` is omitted from headers but still lands in the request log once the final usage chunk arrives.
- **The request log write happens only for requests that reach routing/cache/provider** — `ok`, `cache_hit`, and `upstream_error` (`docs/DATA_MODEL.md` §Request Log Entry). Auth failure, allowlist rejection, rate limit, and budget exhaustion are *not* written to Postgres — they're edge-tier rejections, observed via Prometheus counters and structured stdout logs instead. See ADR-013: a per-rejection database write turns the checks meant to protect the gateway from abuse into a resource-exhaustion vector against Postgres itself.

## Layering (see ADR-007)

```
domain/            pure Python — no framework or I/O imports
  entities:         VirtualKey, Provider, ModelAlias, ModelPrice,
                     RequestLogEntry, UsageRecord, CacheEntry
  value_objects:     Cost, SimilarityScore, RouteDecision

application/        use cases + ports (interfaces), no concrete I/O
  use_cases:         ChatCompletionUseCase, RoutingService, CacheDecisionService
  ports:             ProviderPort, CachePort, RateLimiterPort, BudgetPort,
                     AccountingPort (merges what were separately-named
                     RequestLogPort/UsageRepositoryPort — see ADR-016: the
                     usage-aggregate increment and the request-log insert
                     for one completed request are never written
                     independently, so one atomic, never-raising port
                     reflects that better than two)

infrastructure/      port implementations — the only layer that imports
                     SQLAlchemy, redis-py, httpx, sentence-transformers
  db/                SQLAlchemy models, repositories, Alembic migrations
                     (repositories.py: write-path AccountingPort/CachePort
                     impls + admin/dashboard reporting queries, ADR-025;
                     account_repository.py: accounts + self-service key
                     ownership/rotation, ADR-026 — a separate module since
                     neither is a `ChatCompletionUseCase` port)
  cache/             Redis-backed rate limiter + budget adapters,
                     semantic cache store
  providers/         HTTP provider adapters (mock alpha/beta, future real
                     providers) implementing ProviderPort
  embeddings/         local embedding model wrapper (thread-pool offloaded)
  auth/              password hashing (bcrypt) for self-service accounts —
                     infrastructure-only per ADR-007, never imported by
                     domain/application

api/                 FastAPI routers, Pydantic schemas, middleware chain,
                     dependency injection wiring, Jinja2 templates:
                     public marketing pages, auth (register/login), the
                     self-service tenant dashboard, and the admin console
                     (ADR-008/ADR-026)
```

Dependencies point inward only: `api/` depends on `application/`, `application/` depends on `domain/` and its own port *interfaces*, and `infrastructure/` implements those interfaces without `application/` or `domain/` ever importing from `infrastructure/`. This is what makes `ChatCompletionUseCase` testable against an in-memory fake `ProviderPort` instead of the real mock HTTP servers — the Must Have requirement that provider integration sit "behind an adapter so it can be pointed at mocks in tests."

## Proposed Directory Tree

```
prism-llm-gateway/
├── data/                       (provided — unchanged)
├── scripts/                    (provided — unchanged)
├── docs/
├── src/
│   └── prism/
│       ├── domain/
│       ├── application/
│       ├── infrastructure/
│       │   ├── db/
│       │   ├── cache/
│       │   ├── providers/
│       │   └── embeddings/
│       ├── api/
│       │   ├── routers/        (chat completions, public marketing pages,
│       │   │                    auth [register/login/logout], dashboard
│       │   │                    [self-service keys], admin [usage/logs/
│       │   │                    cache-stats/console])
│       │   ├── schemas/
│       │   ├── middleware/
│       │   └── templates/      (Jinja2: shared base layout + landing,
│       │                        pricing, docs, login, register, dashboard,
│       │                        admin console — all server-rendered, no
│       │                        frontend build step, per ADR-008)
│       └── config/              (pydantic-settings, seed-data loaders)
├── tests/
│   ├── unit/                    (domain + application, no I/O)
│   └── integration/             (against mocks / testcontainers)
├── alembic/
├── docker-compose.yml           (gateway, postgres, redis, mock-alpha, mock-beta)
├── pyproject.toml
└── README.md
```

## What We're Deliberately Not Building

- **No message queue between metering and logging.** The request log write and the usage increment happen synchronously in the request path (fast, single Postgres round-trip); a queue would add operational complexity with no correctness or latency benefit at this scale.
- **No microservices split.** Routing, caching, and metering are modules within one process, not separate deployables — there's no independent scaling or deployment cadence requirement that would justify the network hop and operational overhead.
- **No CQRS or event sourcing.** No divergent read/write model and no audit-replay requirement exists here; the request log table already *is* the audit trail.
- **No custom load balancer / service mesh.** Provider selection (primary + fallback chain) is application-level logic, not infrastructure — there's exactly two mock providers and it's a routing decision, not a traffic-shaping problem at scale.

## Cross-References

- Entity field definitions: `docs/DATA_MODEL.md`.
- Endpoint shapes, headers, error mapping: `docs/API_CONTRACT.md`.
- Why each of these choices was made, alternatives, and tradeoffs: `docs/decisions.md`.
