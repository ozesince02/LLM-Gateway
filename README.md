# Prism — an AI-native LLM Gateway

One OpenAI-compatible endpoint in front of every model you use. Prism authenticates callers,
enforces per-tenant rate limits and monthly budgets, classifies each prompt's difficulty and routes
it to the tier it deserves, answers repeat prompts from a semantic cache before paying for the same
tokens twice, fails over across providers on outage or rate limit, streams token-by-token, and
meters every dollar spent — all behind the same `/v1/chat/completions` contract, whichever model
actually answers.

This is a capstone project. `PRISM_PROBLEM_STATEMENT.md` is the fixed assignment; `docs/roadmap.md`
adapts it into concrete, stack-specific milestones, and `docs/decisions.md` records every
architectural decision (and its alternatives) made along the way — including a deliberate scope
expansion in Milestone 5, described below, that goes beyond what the assignment requires.

## Table of Contents

- [Quickstart](#quickstart)
- [What's Actually Running](#whats-actually-running)
- [Local Development (Without Docker)](#local-development-without-docker)
- [Configuration & Environment Variables](#configuration--environment-variables)
- [Seed Data & Demo Credentials](#seed-data--demo-credentials)
- [Product UI (Marketing Site, Self-Service Accounts, Dashboards)](#product-ui-marketing-site-self-service-accounts-dashboards)
- [API Overview](#api-overview)
- [Testing](#testing)
- [Verification Scripts](#verification-scripts)
- [Observability](#observability)
- [Architecture & Design Decisions](#architecture--design-decisions)
- [Project Structure](#project-structure)
- [Known Limitations](#known-limitations)
- [Milestone Status](#milestone-status)
- [Roadmap: Beyond This Project](#roadmap-beyond-this-project)

## Quickstart

Requires Docker and Docker Compose. Brings up the gateway, Postgres, Redis, and two mock model
providers (`alpha`, `beta`) — everything needed to run the whole system, including the semantic
cache and `auto` router, fully offline (the embedding model is baked into the image at build time).

```bash
docker compose up --build
```

Wait for all five containers to report healthy (`docker compose ps`), then:

```bash
curl http://localhost:8080/health
# {"status":"ok"}
```

Open `http://localhost:8080` in a browser for the landing page, or jump straight to
`http://localhost:8080/register` to create an account and get a virtual key — it works immediately,
no restart needed:

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer <your-new-key-from-the-dashboard>" \
  -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "hi"}]}'
```

Or skip registration and use one of the four pre-seeded demo keys (see
[Seed Data & Demo Credentials](#seed-data--demo-credentials)):

```bash
curl http://localhost:8080/v1/chat/completions \
  -H "Authorization: Bearer prism-sk-search-1a2b3c" \
  -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "What is a message queue?"}]}'
```

Every response carries the header contract:

| Header | Meaning |
|---|---|
| `x-prism-provider` | which provider/model actually answered, e.g. `alpha/alpha-small` |
| `x-prism-cache` | `hit` or `miss` |
| `x-prism-fallback` | `true` only when a fallback provider served the request |
| `x-prism-cost-usd` | computed cost in USD (`0` on a cache hit; omitted on streaming responses) |

To stop everything: `docker compose down` (add `-v` to also drop the Postgres volume and start
fresh).

## What's Actually Running

| Service | Port | Purpose |
|---|---|---|
| `gateway` | `8080` | The FastAPI app — data plane, admin plane, product UI |
| `mock-alpha` | `9001` | Primary mock provider (`alpha-small`, `alpha-large`) |
| `mock-beta` | `9002` | Fallback mock provider (`beta-small`, `beta-large`) |
| `postgres` | `5432` | Virtual keys, accounts, usage records, request log, cache entries |
| `redis` | `6379` | Rate-limit counters, budget fast-path counters |

Alembic migrations run automatically on every container start (`docker-entrypoint.sh`) — the schema
is always current with no manual step.

### Injecting Provider Failures (for the failover demo)

The mock providers accept live admin config changes:

```bash
# Take alpha down — the next `fast` request fails over to beta with x-prism-fallback: true
curl -X POST http://localhost:9001/admin/config -d '{"mode": "down"}'

# Make alpha slow instead — proves the gateway's timeout keeps the client from hanging
curl -X POST http://localhost:9001/admin/config -d '{"mode": "ok", "latency_ms": 3000}'

# Make alpha flaky — proves retry-with-backoff absorbs transient failures
curl -X POST http://localhost:9001/admin/config -d '{"mode": "ok", "fail_rate": 0.3}'

# Restore it
curl -X POST http://localhost:9001/admin/config -d '{"mode": "ok"}'
```

## Local Development (Without Docker)

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync                      # installs into .venv, including dev tools (pytest, ruff)
```

Run Postgres and Redis (via Docker, or your own local instances), then run the two mock providers
and the gateway directly:

```bash
uv run python scripts/mock_provider.py --port 9001 --name alpha &
uv run python scripts/mock_provider.py --port 9002 --name beta &

uv run alembic upgrade head   # apply migrations
uv run uvicorn prism.api.app:app --reload --port 8080
```

By default the gateway expects Postgres/Redis on `localhost` (see
[Configuration](#configuration--environment-variables)) and `data/gateway_config.sample.json`, which
points at the mock providers on `localhost:9001`/`9002` — the right file for running everything
outside Docker. `data/gateway_config.docker.json` is the Compose-networking variant (service names
instead of `localhost`) and is only used inside `docker-compose.yml`.

## Configuration & Environment Variables

All settings are `PRISM_`-prefixed environment variables (see `src/prism/config/settings.py`), or a
`.env` file in the project root. Every field has a workable default for local development.

| Variable | Default | Purpose |
|---|---|---|
| `PRISM_HOST` | `0.0.0.0` | Bind address |
| `PRISM_PORT` | `8080` | Bind port |
| `PRISM_LOG_LEVEL` | `INFO` | Structured stdout log level |
| `PRISM_ADMIN_TOKEN` | `dev-admin-token` | Static bearer token for `/admin/*` (ADR-009) — **change this in any real deployment** |
| `PRISM_SESSION_SECRET_KEY` | `dev-session-secret-key` | Signs the account/admin session cookie (ADR-026) — **change this in any real deployment** |
| `PRISM_MODEL_PRICING_PATH` | `data/model_pricing.json` | Cost-per-token price table |
| `PRISM_SEED_KEYS_PATH` | `data/seed_keys.json` | Seed tenants, synced into Postgres at startup |
| `PRISM_GATEWAY_CONFIG_PATH` | `data/gateway_config.sample.json` | Providers, model aliases, retry policy |
| `PRISM_ROUTING_EXAMPLES_PATH` | `data/routing_examples.jsonl` | Hand-labeled examples the `auto` router's k-NN classifier votes against |
| `PRISM_EMBEDDING_MODEL_NAME` | `paraphrase-MiniLM-L6-v2` | Local `sentence-transformers` model (semantic cache + `auto` router) — must match whatever is baked into the Docker image |
| `PRISM_ROUTING_KNN_K` | `5` | Neighbors considered by the `auto` router's vote (kept odd to avoid ties) |
| `PRISM_PROVIDER_CONNECT_TIMEOUT_S` | `5.0` | Upstream connect timeout |
| `PRISM_PROVIDER_READ_TIMEOUT_S` | `30.0` | Upstream read timeout |
| `PRISM_DATABASE_URL` | `postgresql+asyncpg://prism:prism@localhost:5432/prism` | Postgres connection string |
| `PRISM_REDIS_URL` | `redis://localhost:6379/0` | Redis connection string |
| `PRISM_REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD` | `5` | Consecutive Redis failures before the shared circuit breaker opens |
| `PRISM_REDIS_CIRCUIT_BREAKER_RESET_TIMEOUT_S` | `10.0` | How long the breaker stays open before a recovery probe |

`docker-compose.yml` overrides `PRISM_GATEWAY_CONFIG_PATH`, `PRISM_DATABASE_URL`, `PRISM_REDIS_URL`,
and `PRISM_LOG_LEVEL` for the containerized network; everything else uses its default.

## Seed Data & Demo Credentials

Four tenants are seeded from `data/seed_keys.json` and upserted into Postgres at every startup —
they're admin-provisioned demo data, not self-registered accounts, and have no dashboard login:

| Team | Virtual Key | Budget/mo | Rate Limit | Allowlist | Semantic Cache | Demo Purpose |
|---|---|---|---|---|---|---|
| search | `prism-sk-search-1a2b3c` | $50 | 60 rpm | `fast` | on (0.92) | normal traffic + cache demo |
| research | `prism-sk-research-4d5e6f` | $500 | 300 rpm | `fast`, `smart`, `auto` | off | `auto` routing demo |
| free-tier | `prism-sk-free-7g8h9i` | $5 | 10 rpm | `fast` | on (0.85) | rate-limit demo |
| budget-demo | `prism-sk-budget-demo-0j1k2l` | $0.00001 | 60 rpm | `fast` | off | budget-exhaustion demo (first request consumes it, second is `budget_exceeded`) |

Admin console: default token is `dev-admin-token` (`PRISM_ADMIN_TOKEN`).

Editing `data/seed_keys.json`, `data/gateway_config.sample.json` (or `.docker.json`), or
`data/model_pricing.json` takes effect on the next gateway restart — `config_loaded` in the startup
logs cross-validates every alias's models against both the provider list and the price table, and
fails loudly rather than serving with a broken config.

## Product UI (Marketing Site, Self-Service Accounts, Dashboards)

Milestone 5's Must Have bar is just three read-only admin APIs and a bare Jinja2 console — that
alone would satisfy grading (`docs/roadmap.md`, ADR-025/ADR-026 in `docs/decisions.md`). This
project deliberately goes further, as a portfolio/resume decision, not a grading requirement:

| Route | Auth | What it is |
|---|---|---|
| `/` , `/pricing` , `/docs` | public | Marketing site and quickstart docs |
| `/register` , `/login` | public | Self-service account creation / sign-in |
| `/dashboard` | account session | Own keys, own usage, own recent requests, cache hit rate; create/rotate/disable your own keys |
| `/admin/login` | public | One-time admin-token entry, stashes it in a session |
| `/admin/console` | admin session (or the raw bearer token) | Usage by key, recent requests, cache hit rate — **all** tenants |

Registering creates one starter virtual key immediately usable on the data plane (no restart) — the
demo flow is: register live, hit `/v1/chat/completions` with the new key, refresh the dashboard and
watch the request appear. The four seeded demo tenants above are untouched by any of this — they
have no account and can't log in, and keep authenticating exactly as they always have for the
grading scripts.

Both the admin plane's static bearer token and the tenant plane's per-account credentials are
described, with the reasoning for keeping them as two separate mechanisms, in ADR-026
(`docs/decisions.md`).

## API Overview

Full request/response shapes, headers, and error mapping: **`docs/API_CONTRACT.md`**.

### Data plane

`POST /v1/chat/completions` — OpenAI-compatible, `Authorization: Bearer <virtual-key>`. Supports
`"model": "fast" | "smart" | "auto"` or a literal provider model name, and `"stream": true` for SSE.

| Rejection | Status | `error.type` |
|---|---|---|
| Missing/unknown key | 401 | `authentication_error` |
| Model not on allowlist | 403 | `model_not_allowed` |
| Rate limit exceeded | 429 | `rate_limit_exceeded` |
| Budget exhausted | 402 | `budget_exceeded` |
| Unknown model/alias | 404 | `not_found_error` |
| All providers failed | 502 | `upstream_error` |

### Admin plane

`GET /admin/usage[?key=&from=&to=]`, `GET /admin/logs[?key=&limit=]`, `GET /admin/cache/stats[?key=]`
— JSON, admin-token or admin-session authenticated.

### Self-service plane

`POST /auth/register`, `POST /auth/login`, `POST /auth/logout`, `GET /dashboard/refresh`,
`POST /dashboard/keys`, `POST /dashboard/keys/{key}/rotate`, `POST /dashboard/keys/{key}/disable` —
session-cookie authenticated, scoped to the signed-in account's own keys.

### Operational

`GET /health`, `GET /metrics` (Prometheus).

## Testing

```bash
uv run pytest              # default suite — no Docker/Postgres/Redis required
uv run ruff check src tests
```

The default suite runs entirely against in-memory fakes (`tests/fakes.py`) behind every port —
`ProviderPort`, `CachePort`, `RateLimiterPort`, `BudgetPort`, `AccountingPort`, `EmbeddingPort`,
`RoutingService` — via the app factory's injectable lifespan (`tests/integration/conftest.py`), so
the whole HTTP stack (routers, middleware, error handling) is exercised without any real
infrastructure.

An opt-in suite runs against **real** Postgres/Redis and the real embedding model — the tests a fake
can't actually prove (no-lost-updates under real concurrency, real cosine-similarity behavior on the
graded paraphrase pairs, a real unique-email constraint):

```bash
docker compose up -d postgres redis
uv run pytest -m integration_infra
```

**`docs/TESTING.md`** is a from-scratch companion doc covering the full testing methodology — what
each of the five testing layers proves and why, a real concurrency result (50 concurrent writes, 0
lost updates), and an interview-prep Q&A section. Worth reading even if you're not touching test
code — it's written to be a standalone reference.

## Verification Scripts

```bash
# Contract compliance: auth, headers, streaming, cache hit/miss behavior
uv run python scripts/smoke_test.py --url http://localhost:8080 --key prism-sk-search-1a2b3c --model fast

# Correctness under concurrency: over-admission and accounting-total reconciliation
uv run python scripts/load_test.py --url http://localhost:8080 --key prism-sk-free-7g8h9i \
    --model fast --requests 30 --concurrency 10 --rpm-limit 10

# auto router accuracy against the labeled eval set
uv run python scripts/routing_eval.py --url http://localhost:8080 --key prism-sk-research-4d5e6f

# Supplementary: latency percentiles (p50/p90/p95/p99) + throughput across concurrency
# levels, and a cache hit-vs-miss latency comparison — not a graded script, written to
# produce docs/TESTING.md's performance numbers
uv run python scripts/bench_latency.py --url http://localhost:8080 --key prism-sk-research-4d5e6f
```

Full expectations for each: `docs/EVALUATION_GUIDE.md`. A full run against a freshly reset stack,
with results and explanations, is captured in **`docs/VERIFICATION_REPORT.md`** — smoke test 17
passed/1 documented WARN/0 failed, load test zero over-admission with cost reconciling exactly,
routing eval **85.0%** accuracy, and a live failure-drill (down/slow/flaky/restored) with the
resulting request-log rows and metrics. A step-by-step, pre-verified recording script for the demo
video is in **`docs/DEMO_SCRIPT.md`**.

## Observability

- Structured, single-line stdout logs (`prism.api.middleware.logging`), one per request,
  correlated by `request_id`.
- Prometheus metrics at `GET /metrics` — request counts/latency, upstream errors, fallbacks,
  rejections by reason, cache lookups/failures, `auto` routing decisions, embedding latency,
  accounting/cache write failures, admin API calls, account registrations, and self-service key
  creation.
- Every *completed* request (`ok` / `cache_hit` / `upstream_error`) is durably logged to Postgres
  (`request_log`); edge-tier rejections (auth/allowlist/rate-limit/budget) are deliberately **not**
  — they're observed via metrics and stdout logs only (ADR-013 — a per-rejection database write
  would turn the check meant to protect the gateway from abuse into a resource-exhaustion vector
  against Postgres itself).

## Architecture & Design Decisions

- **`docs/architecture.md`** — system summary, request-flow diagram, layering, directory tree.
- **`docs/DATA_MODEL.md`** — every persisted entity and its required fields.
- **`docs/decisions.md`** — every ADR: alternatives considered, tradeoffs, and interview questions
  for each. Highlights:
  - **Routing** (ADR-022): the `auto` alias classifies via k-NN cosine similarity against a
    hand-authored labeled example set, reusing the same embedding infrastructure the cache uses —
    beats a length-only baseline (~60%) at **85% accuracy** on the graded eval set.
  - **Cache scoping** (ADR-020/021): semantic cache keyed by `(virtual_key, alias)` — never crosses
    a tenant boundary, and shares entries between a literal `fast` request and an `auto` request
    that classified to `fast`.
  - **Budget accounting** (ADR-002/ADR-016): a single atomic `INSERT ... ON CONFLICT DO UPDATE`,
    never a read-then-write, with the usage increment and the request-log insert in one Postgres
    transaction — no lost updates under concurrency (proven against real Postgres in
    `tests/integration_infra`).
- **`docs/roadmap.md`** — how the assignment was adapted into milestones, and each milestone's
  actual verification record.
- **`docs/learning_notes.md`** / **`docs/interview_questions.md`** — the concepts behind each
  decision, and how to defend it out loud.

## Project Structure

```
prism-llm-gateway/
├── data/                       # provided seed data + gateway config (Docker/local variants)
├── scripts/                    # smoke test, load test, routing eval, mock providers
├── docs/                       # architecture, data model, API contract, decisions, roadmap
├── alembic/                    # migrations, run automatically on container start
├── src/prism/
│   ├── domain/                 # entities, value objects, errors — no framework imports
│   ├── application/            # use cases + port interfaces (ChatCompletionUseCase, RoutingService, ...)
│   ├── infrastructure/         # port implementations: db/, cache/, providers/, embeddings/, auth/
│   └── api/                    # FastAPI routers, schemas, middleware, Jinja2 templates
├── tests/
│   ├── unit/                   # pure domain/application logic, no I/O
│   ├── integration/            # full FastAPI app against fakes, no Docker required
│   └── integration_infra/      # opt-in, real Postgres/Redis/embedding model
├── docker-compose.yml
├── Dockerfile
└── pyproject.toml
```

## Known Limitations

Named, accepted simplifications — not accidental gaps:

- **Single-instance rate limiting and self-service key registration.** Redis-backed but assumes one
  gateway process; a fixed window (`INCR`+`EXPIRE`) allows up to 2x the configured rate in a burst
  straddling a window boundary (ADR-003). A newly self-registered key is written into the running
  process's in-memory hot-path dict directly (ADR-026) — a second gateway instance wouldn't see it
  without a shared cache.
- **`req_cache_b1`/`b2` does not hit** against the chosen embedding model (`paraphrase-MiniLM-L6-v2`)
  — investigated across 8 scoring approaches (ADR-023), a real, bounded, documented gap. The graded
  qualifying pair (`req_cache_a1`/`a2`/`a3`) behaves exactly as required.
- **No email verification, password reset, CSRF protection, or login-attempt throttling** on the
  self-service auth forms (ADR-026) — reasonable for a demo, not production-ready as shipped.
- **Pricing page is informational only** — every self-registered key gets the same default tier
  regardless of which card is read; there's no billing system behind it.
- **No real provider integration tested** — verified entirely against the two provided mock
  providers, per the assignment's own scope. See `docs/roadmap.md` §Beyond the Capstone for the
  checklist to follow before pointing this at a real, metered provider.

## Milestone Status

| Milestone | Scope | Status |
|---|---|---|
| 0 | Scope & architecture | Done |
| 1 | Core pass-through | Done |
| 2 | Keys, limits, budgets | Done |
| 3 | Streaming & reliability | Done |
| 4 | Semantic intelligence (cache + `auto` router) | Done |
| 5 | Admin console, self-service product UI, verification | Admin APIs/console, product UI, and full scripted verification done (`docs/VERIFICATION_REPORT.md`); demo video recording is the one remaining manual step (script ready: `docs/DEMO_SCRIPT.md`) |
| 6 | Optional Good-to-Have pass | Not started |

Full detail and verification evidence per milestone: `docs/roadmap.md`.

## Roadmap: Beyond This Project

The current UI (marketing site, dashboard, admin console) is deliberately server-rendered Jinja2 +
vanilla JS (ADR-008) — the right call for this capstone, where console polish isn't graded. The
plan, once the gateway and this UI pass are both fully verified, is to rebuild the frontend layer on
a modern, in-demand framework (Next.js is the leading candidate) as a separate later phase. What
that would actually involve — splitting FastAPI into a pure JSON API, a cross-origin session/auth
story, converting the HTML-form endpoints to JSON — is written up in `docs/roadmap.md` §Future UI
Migration.
