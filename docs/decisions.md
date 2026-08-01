# Prism — Architecture Decision Records

Every entry follows the same template: **Context → Decision → Alternatives Considered → Tradeoffs → Why **.

This log is append-only in spirit: when a decision changes, add a new ADR that supersedes the old one rather than editing history away. Cross-references to the capstone spec use section names from `PRISM_PROBLEM_STATEMENT.md`, `docs/API_CONTRACT.md`, `docs/DATA_MODEL.md`, and `docs/EVALUATION_GUIDE.md`.

---

## ADR-001: Language & Framework — Python + FastAPI

**Context.** The capstone is explicitly language-agnostic (`PRISM_PROBLEM_STATEMENT.md` §Language and Stack). The gateway's hardest requirements are I/O-bound and correctness-bound: non-buffered SSE pass-through, concurrent-safe counters, adapters over multiple upstreams and a database.

**Decision.** Python 3.12, FastAPI as the web framework, `httpx` (async) for upstream calls.

**Alternatives Considered.**
- **Node.js + TypeScript** — comparable async I/O model, arguably the most common real-world choice for this exact product category (LiteLLM's proxy, Portkey). Weaker local-embedding ecosystem for ADR-004.
- **Go** — best-in-class concurrency primitives (goroutines, channels, `sync/atomic`) and the strongest "systems engineer" interview signal. Weakest AI/embedding ecosystem; more verbose for a capstone timeline.
- **Java + Spring Boot** — most natural fit for `CLAUDE.md`'s SOLID/DDD framing, mature enterprise conventions. Heaviest boilerplate and slowest iteration speed of the four.

**Tradeoffs.** Python's GIL prevents true CPU parallelism within one process. This matters little here because the gateway is I/O-bound (network calls to providers, Postgres, Redis) — the event loop yields on every one of those. The one CPU-bound piece, local embedding inference (ADR-004), is short-lived per call and is offloaded to a thread pool (`run_in_executor`) so it never blocks the event loop handling other requests. If profiling later shows embedding inference as a bottleneck, the fallback is a small dedicated embedding worker process — noted here, not built until proven necessary.

**Why.** FastAPI gives Pydantic-validated request/response models for free, which maps directly onto the OpenAI wire format we must match exactly (`docs/API_CONTRACT.md`). It also matches the language of the provided verification scripts (`scripts/*.py`), lowering the friction of reading and extending them. A FAANG-scale gateway would likely be Go or a compiled language for raw throughput per core; a startup optimizes for developer velocity and ecosystem breadth first and re-platforms hot paths later if profiling demands it — this project explicitly optimizes for the startup end of that spectrum, and says so.


---

## ADR-002: Persistent Store — PostgreSQL

**Context.** The project is graded 25% on "gateway correctness under pressure" (`PRISM_PROBLEM_STATEMENT.md` §Assessment Criteria), specifically: no lost updates on budget/usage counters, zero rate-limit over-admission under concurrency (`docs/EVALUATION_GUIDE.md` §Load Test).

**Decision.** PostgreSQL as the system of record for virtual keys, usage records, request logs, and cache entries.

**Alternatives Considered.**
- **SQLite** — zero external dependency, single file, fastest to stand up. Its single-writer lock model makes "correct under concurrent writes" true almost by accident (global serialization) rather than by a demonstrable technique — a weaker interview story, and a bottleneck under real concurrent load.
- **MongoDB** — a natural document shape for request-log entries (heterogeneous, append-mostly) and has atomic `findAndModify`-style increments. Less natural for the relational entities here (keys ↔ usage aggregates ↔ request logs is a straightforward foreign-key graph), and less conventional in gateway infrastructure generally.

**Tradeoffs.** One more container in local dev and the demo environment, mitigated by Docker Compose (`docker compose up` brings up gateway + Postgres + Redis + both mocks in one command).

**Why.** Postgres lets us demonstrate the actual correctness technique the grader is looking for — an atomic, single-round-trip increment (`UPDATE usage_records SET spent_usd = spent_usd + $1 WHERE virtual_key = $2 RETURNING spent_usd`) instead of a read-then-write race — plus real transaction isolation semantics to discuss. This is the kind of decision `docs/DATA_MODEL.md` explicitly asks for ("Decide and document whether a request admitted concurrently... may slightly overshoot the budget, and by how much" — see ADR-003 for the overshoot policy).


---

## ADR-003: Rate Limiting & Budget Admission — Redis, Not In-Process

**Context.** `PRISM_PROBLEM_STATEMENT.md` explicitly permits an in-memory, single-instance rate limiter for Must Have, as long as it's race-safe (§Acceptable Simplifications), and calls out read-then-write admission as a named mistake to avoid (§Avoid These Mistakes).

**Decision.** Rate limiting and budget pre-admission checks are backed by Redis from the start, using atomic primitives (`INCR` + `EXPIRE` for the requests-per-minute sliding window; a Lua script where a check-and-increment must be atomic across two keys). Postgres remains the durable source of truth for usage/budget; Redis holds the fast-path counters used for the hot-path admission decision.

**Alternatives Considered.**
- **Pure in-process** (e.g., a `dict` + `asyncio.Lock`, or a token-bucket object per key) — explicitly acceptable per spec, zero extra infrastructure, and correct for a single instance. Rejected here because it's a dead end: the Stretch goal (distributed rate limiting across instances) would require rebuilding this from scratch, and Redis's atomic counter pattern is the actual production answer teams reach for.
- **Postgres-only counters** — reuses ADR-002's atomicity story, no new infrastructure. Rejected for the hot path specifically because a rate-limit check on every single request adds DB round-trip latency to every request, including ones that get rejected in microseconds against an in-memory store elsewhere.

**Tradeoffs.** One more moving part in local dev and the demo (mitigated by Docker Compose, same as ADR-002). Two sources of counters (Redis fast-path, Postgres durable) means a documented reconciliation story is required — Redis is advisory/fast-path for admission, Postgres's request log is authoritative for the usage API, and the two are kept in sync by writing to Postgres on every completed request regardless of the Redis decision.

**Why.** This is a case where the Must Have bar (in-process is fine) is intentionally exceeded because the *production-grade version costs almost nothing extra to build now* — the interface (`RateLimiterPort`, `BudgetPort`) is identical either way; only the implementation differs. Building the Redis-backed version first also means the Stretch goal (multi-instance correctness) is already satisfied as a side effect, not a separate project.


**Resolved by ADR-012** (hybrid fail-open/fail-closed policy, per check, behind a circuit breaker) and **ADR-013** (rejections are observed via metrics/logs, not written to Postgres).

---

## ADR-004: Semantic Cache Similarity — Local Embedding Model

**Context.** `PRISM_PROBLEM_STATEMENT.md` §Acceptable Simplifications allows an embeddings API, a local embedding model, or a documented substitute (e.g., normalized bag-of-words cosine similarity) — but exact-match-only caching does not satisfy the requirement, and the provided paraphrase pairs (`req_cache_a1`/`a2`, `req_cache_b1`/`b2`) must hit.

**Decision.** A local embedding model (`sentence-transformers`, model `all-MiniLM-L6-v2`) computes a dense vector per prompt; similarity is cosine distance against stored vectors, compared to each key's configured `similarity_threshold`.

**Alternatives Considered.**
- **Free-tier hosted embeddings API** (e.g., Gemini) — no local model to load, but adds a network dependency and API-key management to a code path that's supposed to be fast and demo-reliable; a broken internet connection would silently degrade the cache to always-miss.
- **Documented heuristic** (normalized bag-of-words / TF cosine) — zero dependencies, explicitly acceptable per spec, and legitimate. Weaker semantic matching (it's really lexical overlap, not meaning), and a less interesting portfolio artifact for a project whose whole premise is "the gateway makes AI decisions in the hot path."

**Tradeoffs.** First run downloads a small (~80MB) model; inference is CPU-bound (mitigated per ADR-001 by running it off the event loop thread). The vector *storage* mechanism (Postgres `pgvector` extension vs. an in-process/Redis vector index) is a **separate, deliberately deferred decision** — flagged here, to be made and documented as its own ADR when the Semantic Intelligence milestone starts, once we know the realistic cache size and query pattern.

**Why.** Real embeddings, not a lexical substitute, is the version of this feature that's actually interesting to explain in an interview and that generalizes to a real product — the heuristic path is explicitly the "minimum bar" option in the spec's own language ("a clearly documented local substitute"). Running it locally keeps the whole gateway demo-able fully offline, which matters for a live demo more than API-based embeddings' marginally better quality would.


---

## ADR-005: ORM & Migrations — SQLAlchemy 2.0 (async) + Alembic, with Raw SQL on Hot Paths

**Context.** Six-ish relational entities (`docs/DATA_MODEL.md`: Virtual Key, Provider, Model Alias, Model Price, Request Log Entry, Usage Record, Cache Entry) need schema, migrations, and query access from async FastAPI request handlers.

**Decision.** SQLAlchemy 2.0's async ORM for entity modeling and general reads/writes; Alembic for versioned migrations. The one exception: the atomic usage/budget increment from ADR-002 is written as hand-rolled parameterized SQL via SQLAlchemy Core (`text()` or `.execute()` on a raw statement), not the ORM's unit-of-work, so the exact atomic statement is visible and auditable rather than hidden behind ORM session semantics.

**Alternatives Considered.**
- **Raw `asyncpg` everywhere** — maximum control, no ORM "magic" to explain, but meaningfully more boilerplate for ~6 entities with foreign keys, and no migration story (would need Alembic or a hand-rolled equivalent anyway).
- **A lighter query builder** (e.g., `SQLModel`, `piccolo`) — less mature migration tooling than Alembic for this scope.

**Tradeoffs.** Two query styles in one codebase (ORM + a handful of raw statements) is a real maintenance cost — mitigated by keeping the raw-SQL exception narrowly scoped to the two or three genuinely hot, correctness-critical increments, and documenting why each one is raw SQL inline.

**Why.** ORM for the 95% of code that's straightforward CRUD (keys, logs, cache entries) optimizes for readability and safe schema evolution via Alembic. Raw SQL for the increment paths optimizes for the property that actually matters there: a reviewer (or grader) can look at one line and see exactly what's atomic, without tracing through SQLAlchemy's session/flush lifecycle.


---

## ADR-006: Packaging — `uv` + `pyproject.toml`

**Context.** Need a dependency manager and virtual environment tool for a multi-package Python project (gateway, tests, scripts already provided separately).

**Decision.** `uv` for dependency resolution, locking, and virtual environment management, with a single `pyproject.toml` as the source of truth.

**Alternatives Considered.**
- **`pip` + `requirements.txt`** — universally understood, but no lockfile-by-default discipline and slower installs.
- **Poetry** — mature, widely used, similar guarantees to `uv`, but noticeably slower dependency resolution and a heavier tool.

**Tradeoffs.** `uv` is newer than Poetry/pip; a reviewer unfamiliar with it needs one extra sentence of README explanation. Minor, and worth it for install speed alone during iterative development.

**Why.** `uv` has become the fast-moving default in the Python ecosystem for new projects (written in Rust, dramatically faster installs and resolution than pip/Poetry), and a single `pyproject.toml` avoids the classic `requirements.txt` + `requirements-dev.txt` + `setup.py` sprawl.


---

## ADR-007: Layering — Clean Architecture (domain / application / infrastructure / api)

**Context.** Two Must Have requirements point directly at this: "Keep the provider integration behind an adapter so it can be pointed at mocks in tests" (`PRISM_PROBLEM_STATEMENT.md` §Technical Requirements), and the routing/cache decisions are the parts actually graded on quality (`docs/EVALUATION_GUIDE.md` §Routing Eval) and need to be unit-testable without a live DB, Redis, or provider.

**Decision.** Four layers, dependencies pointing inward:
- `domain/` — entities and value objects (VirtualKey, RequestLogEntry, UsageRecord, CacheEntry, Cost, SimilarityScore), pure Python, no framework or I/O imports.
- `application/` — use cases (`ChatCompletionUseCase`, `RoutingService`) and the *ports* they depend on (`ProviderPort`, `CachePort`, `RateLimiterPort`, `BudgetPort`) expressed as interfaces/protocols, not implementations.
- `infrastructure/` — the port implementations: SQLAlchemy repositories, Redis limiter/budget adapters, HTTP provider adapters (including the mock providers and, later, any real one), the embedding model wrapper.
- `api/` — FastAPI routers, Pydantic request/response schemas, the middleware chain (auth → allowlist → rate limit → budget), wiring/dependency injection.

**Alternatives Considered.**
- **Flat/pragmatic structure** (routes call a service module that calls the DB directly) — faster to write initially, but makes "test the routing decision without a live provider" require monkeypatching instead of substituting an adapter — directly undermines the Must Have testability requirement.
- **Full CQRS / event sourcing** — explicitly rejected as overengineering for this scope; there's no read/write model divergence or audit-replay requirement here that would justify it.

**Tradeoffs.** More files and more indirection than a flat structure, and a real learning curve if unfamiliar with dependency inversion. Justified specifically because the *tests that matter for grading* (cost math, limiter, cache decision, allowlist — `PRISM_PROBLEM_STATEMENT.md` §Technical Requirements) need to run against fakes, not a live stack.

**Why.** This is the textbook case where Clean Architecture earns its complexity rather than being applied by default: the spec itself demands adapter-swappable providers and isolated, testable decision logic. `.claude/principles.md` asks "how would FAANG do this vs. a startup" — a FAANG team would likely go further (separate services, a real message bus between metering and logging); a startup, and this capstone, stop at "one process, cleanly layered, ports swappable in tests" — enough structure to prove the pattern without the operational cost of a distributed system nobody asked for.


---

## ADR-008: Ops Console — Server-Rendered Jinja2 + Vanilla JS Fetch

**Context.** `PRISM_PROBLEM_STATEMENT.md` §Must Have #9 and §Acceptable Simplifications: "a simple page with tables and numbers... UI polish is not graded."

**Decision.** FastAPI serves Jinja2-templated HTML for three views (usage by key, recent requests, cache stats), with small vanilla `fetch()` calls against the existing `/admin/*` JSON APIs for anything that needs to refresh without a full page reload.

**Alternatives Considered.**
- **A separate SPA** (React/Vue + build step) — much more code and a build pipeline for three read-only tables that aren't graded on polish.
- **A notebook/vibe-coded static HTML dump** — explicitly allowed by the spec, but throwing it together with no reuse of the admin API contract risks console numbers silently diverging from the API's numbers.

**Tradeoffs.** Less visually polished than a modern SPA. Explicitly fine — the spec says so directly, and effort here would trade off against Must Have gateway correctness, which is 60% of the grade.

**Why.** The console's job is to *make the admin APIs visible*, not to be a product. Building it as thin views over the same `/admin/*` endpoints used by `scripts/load_test.py`'s reconciliation check means the console can never show numbers that disagree with the API — one source of truth, not two.


**Addendum (Milestone 5, ADR-026).** The console gained a one-time `/admin/login` form: the
operator posts the same static admin token once, and it's stashed in a signed session cookie
(`SessionMiddleware`) for the browser instead of being carried in the console's own URL. This is
still exactly ADR-009's "single shared static secret" model — nothing about the mechanism changed,
only *where the browser keeps it* between requests. `curl`/scripts hitting `/admin/usage` etc.
directly still authenticate with the raw `Authorization: Bearer <admin_token>` header, unaffected.

**Future note (not this pass).** This ADR's reasoning (no SPA, no build step) is scoped to the
capstone itself, where console polish isn't graded. There's a stated future intent to rebuild the
whole UI layer — this console included — on a modern frontend framework (Next.js or similar) once
the gateway and this milestone's verification are both done — deliberately sequenced after, not
instead of, finishing this milestone. When that work starts, it supersedes this ADR with a new one
rather than silently contradicting it.

---

## ADR-009: Admin Auth — Static Bearer Token from Environment Variable

**Context.** `docs/API_CONTRACT.md` §Authentication: "Admin plane: any simple documented mechanism (separate admin token is enough)." Key-management APIs are explicitly Good to Have, not Must Have.

**Decision.** A single static bearer token, read from an environment variable, required on all `/admin/*` routes (including the console).

**Alternatives Considered.**
- **Full RBAC / per-admin accounts** — the natural production evolution, but explicitly out of scope for Must Have and would be built on top of key-management APIs that don't exist yet either.

**Tradeoffs.** One shared secret, no per-admin audit trail. Acceptable and explicitly sanctioned for this scope; noted as a known limitation in the eventual verification report.

**Why.** Matches the spec's own suggested simplification exactly — no invented complexity here.


---

## ADR-010: Provider-for-Model Resolution — Unique Name-Prefix Matching

**Context.** `gateway_config.sample.json`'s model aliases (`fast`, `smart`) resolve to bare model-name strings (e.g. `"alpha-small"`), not `(provider, model)` pairs — the provided config doesn't declare which provider serves which model explicitly. The gateway still needs to find the right `Provider` (base URL, API key) to call for a given model name.

**Decision.** At config-load time, a model name resolves to *whichever configured provider's name it is uniquely prefixed with* (`model_name.startswith(f"{provider.name}-")`). If zero or more than one provider matches, startup fails loudly with a `ConfigError` naming the model and the ambiguity — never a silent guess.

**Alternatives Considered.**
- **Hardcode "split on the last hyphen"** — works for `alpha-small`/`alpha-large` today, but bakes in a naming assumption (exactly one hyphen, provider name has no hyphen) that isn't declared anywhere in the data model and would break silently for a provider named e.g. `azure-openai`.
- **Require an explicit `provider` field per alias entry in gateway config** — the most correct fix, but changes the shape of `gateway_config.sample.json` beyond what's needed to make Milestone 1 work, and DATA_MODEL.md doesn't ask for it.

**Tradeoffs.** Still a convention, not a fully explicit mapping — if a future provider's name isn't a clean prefix of its model names, this breaks (loudly, at startup, not silently at request time). Acceptable for now; flagged as the first thing to revisit if a real (non-mock) provider is added.

**Why.** Resolving against the *actual configured provider list* rather than a hardcoded string-splitting rule means the resolution is validated against real data at load time — if the convention doesn't hold, the gateway refuses to start rather than misrouting a request at 2am.


---

## ADR-011: Docker Compose Networking — A Second, Documented Gateway Config File

**Context.** `data/gateway_config.sample.json`'s provider `base_url` values point at `http://localhost:9001` / `:9002`, correct only when the gateway and mock providers share one network namespace (i.e., running directly on the host). Inside Docker Compose, each service is its own container — `localhost` inside the `gateway` container refers to the gateway container itself, not the `mock-alpha`/`mock-beta` containers.

**Decision.** Added `data/gateway_config.docker.json` — byte-identical to the sample except `base_url` values point at Compose service names (`http://mock-alpha:9001/v1`, `http://mock-beta:9002/v1`). `docker-compose.yml` points the gateway at it via `PRISM_GATEWAY_CONFIG_PATH`; running the gateway directly on the host (outside Compose) still defaults to the original, untouched `gateway_config.sample.json`.

**Alternatives Considered.**
- **`network_mode: host`** so `localhost` resolves the same way in and out of containers — not supported by Docker Desktop on Windows/Mac, only Linux, so it would break the exact environment this is being developed on.
- **Environment-variable templating inside the JSON** (e.g. `${MOCK_ALPHA_HOST}`, substituted at container startup) — more flexible, but adds a templating/substitution step for a problem that a second static file solves with zero added machinery.

**Tradeoffs.** Two config files to keep in sync if providers/aliases/retry settings ever change — mitigated by keeping everything except `base_url` identical, and noting the coupling in both files' `_comment` fields.

**Why.** `PRISM_PROBLEM_STATEMENT.md` explicitly allows extending the provided dataset as long as it's documented and doesn't change verification ("You may extend the dataset, but you must document any added data and how it affects verification") — this adds a file, doesn't modify the original, and provider names/model names/alias names/seed key values are all untouched.


---

## ADR-012: Redis Availability Policy — Hybrid Fail-Open/Fail-Closed with a Circuit Breaker

**Context.** ADR-003 deferred an explicit answer to "what's your policy when Redis is unreachable — fail open or fail closed?" Milestone 2 needs an answer before the rate limiter and budget admission checks are built, since a naive uniform policy is wrong in one direction or the other depending on which check it's applied to.

**Decision.** Fail policy is chosen per check, by the cost of being wrong, not applied uniformly:
- **Rate limiting** (requests-per-minute admission) fails **open** — if Redis is unreachable, the request is admitted. Being wrong here costs a bounded, self-correcting burst of extra traffic for the outage's duration; it does not cost real money.
- **Budget admission** (monthly cost ceiling) fails **closed** — if Redis is unreachable, the request is rejected with a `503`-class "temporarily unable to verify budget" error rather than silently admitted. Being wrong here costs real, only-partially-reversible spend — for the `budget-demo` key specifically, whose entire budget is smaller than one request's cost, over-admission during an outage isn't a rounding error.

Both checks are wrapped in a **circuit breaker** around the Redis client: after a small number of consecutive failures/timeouts, the breaker opens and subsequent calls short-circuit immediately to the check's fail policy above, instead of paying a fresh connection/read timeout on every request during the outage. The breaker periodically half-opens to probe for recovery. This is what actually satisfies "never hang a client" for the admission path — the same requirement ADR-001 already applies to upstream provider calls, applied here to Redis as just another dependency the gateway must not hang on.

**Alternatives Considered.**
- **Uniform fail-open** — simplest, matches "availability over correctness," but turns a Redis outage into an unbounded, un-metered window against every tenant's budget simultaneously — unacceptable given budget correctness is 25% of the grading rubric.
- **Uniform fail-closed** — simplest to reason about, but turns a Redis blip lasting a few seconds into a full gateway outage for every tenant, including ones nowhere near their budget and only rate-limited. Blast radius disproportionate to the actual risk for that check.
- **Retry-with-timeout instead of a circuit breaker** — cheaper to build, but every request during an outage pays a full retry/timeout budget before falling back — exactly the "hung client" failure mode the spec calls out for upstream providers, reproduced here for Redis.

**Tradeoffs.** Two fail policies to implement, test, and explain instead of one — more surface area than a single global switch. A circuit breaker introduces its own state (closed/open/half-open) and its own tuning knobs (failure threshold, reset timeout) that need sane defaults. Mitigated by keeping the breaker generic — it wraps any Redis-backed port, not duplicated per check — and documenting each port's fail policy at the `RateLimiterPort`/`BudgetPort` interface level so the policy is visible without reading the implementation.

**Why.** This extends the reasoning ADR-003 already applies to *why* Redis exists (a fast-path for a hot-path decision) one step further: the fast path needs a defined behavior for its own failure, not just for the happy path. Matching fail policy to each check's financial blast radius is the production-grade version of "fail open vs. fail closed" — the naive framing ("pick one, globally") is the wrong question.


---

## ADR-013: Rejected Requests Are Not Persisted to Postgres

**Context.** `docs/architecture.md`'s original request flow stated the request log write "happens for every path, including rejections," and `docs/DATA_MODEL.md`'s Request Log Entry was scoped as "one per data-plane request, including rejected ones." Revisited before Milestone 2 implements enforcement, because a Postgres row per rejection has a cost the original framing didn't price in.

**Decision.** Postgres's request log table records only requests that were admitted past every edge-tier check and actually reached routing/cache/provider — statuses `ok`, `cache_hit`, and `upstream_error`. Requests rejected at the edge — `rejected_auth`, `rejected_allowlist`, `rejected_rate_limit`, `rejected_budget` — are **not** written to Postgres. They are observed instead through:
- Prometheus counters (e.g. `prism_rejections_total{reason=...}`), scraped via the existing `/metrics` endpoint.
- The existing structured stdout request-logging middleware — one key=value line per rejection, correlated by request id — durable if shipped to a log aggregator, but not a database row.

The line is drawn at "did this request ever reach routing/cache/provider," not "did this request ultimately succeed": `upstream_error` is a completed attempt (it consumed a provider call, possibly retries, real latency) and stays in Postgres; the four `rejected_*` statuses never got that far and are edge-tier observations only. `docs/DATA_MODEL.md`'s Request Log Entry section is updated accordingly.

**Alternatives Considered.**
- **Log every rejection to Postgres too (the original design)** — simplest mental model ("every request gets a row"), closer to the spec's suggested schema. Rejected because a rejected request is, almost by definition, the *cheapest* request to generate — no valid key, no allowlist match, sometimes no auth at all required for some rejection types — which makes "every rejection is a guaranteed DB write" a self-inflicted amplifier: one HTTP request with a garbage `Authorization` header becomes one guaranteed Postgres `INSERT`, free to the sender, with no rate limit protecting the write path itself (that's the very thing being checked). That's a resource-exhaustion vector against Postgres, not just log noise.
- **Rate-limit the rejection-logging path separately from the request itself** — solves the amplification problem but adds a second limiter to build and explain, for data a Counter already represents more usefully (a dashboard wants rejection rate by reason, not 50,000 near-identical rows).

**Tradeoffs.** `GET /admin/logs` can no longer show a queryable historical row for "the last rejected request from key X" — only current-window Prometheus counters and, if shipped somewhere, stdout log lines. This is a real loss of per-event forensic queryability for rejections specifically, accepted because the alternative (unbounded, attacker-influenced Postgres writes) is worse. If a future milestone needs durable, queryable rejection history, the right shape is an aggregate rollup (counts by key/reason/time-bucket, written on a timer) — not a return to per-rejection rows.

**Why.** The DDoS angle, specifically: the whole point of auth/allowlist/rate-limit/budget checks is that they're supposed to be *cheap to reject on* — that's what makes a rate limiter a rate limiter. If every one of those cheap rejections also costs a Postgres round-trip and a durable row, the check meant to protect the gateway from abuse becomes the thing an abuser targets to generate expensive writes: a burst of requests with invalid keys costs the attacker nothing and costs the gateway one `INSERT` each. Keeping rejections in Redis/metrics/stdout only keeps the cost of bad traffic where it's supposed to be — an in-memory counter increment — instead of moving it into the one place that's actually expensive to hammer: a durable transactional write.


---

## ADR-014: Migration Execution — Entrypoint Script Runs Alembic Before Uvicorn Starts

**Context.** Milestone 2 introduces the first real Postgres schema (`virtual_keys`, `usage_records`, `request_log`), managed by Alembic (ADR-005). Something has to actually run `alembic upgrade head` before the gateway can serve a request that touches any of those tables — the local Postgres container and the demo environment both need this to happen automatically, not as a manual step someone forgets.

**Decision.** `docker-entrypoint.sh` runs `alembic upgrade head`, then `exec`s into `uvicorn` (not a subprocess — `exec` makes uvicorn PID 1, so it receives Docker's `SIGTERM` directly for a clean shutdown instead of it being swallowed by a wrapper shell). This runs on every container start; `alembic upgrade head` is a no-op once the schema is current, so it's safe to repeat.

**Alternatives Considered.**
- **A separate one-shot migration service/job in `docker-compose.yml`** (e.g. `depends_on: migrate` with `condition: service_completed_successfully`) — the more correct answer for a real multi-instance deployment, where every replica racing to run migrations concurrently against the same database is a real hazard (Alembic takes a lock, but N replicas all blocking on that lock at startup is still wasted work and a slower rollout). Not built now: this capstone runs one gateway instance, so the race that motivates a separate migration step doesn't exist yet.
- **Run migrations inside the FastAPI lifespan handler** — one fewer moving part (no separate script), but conflates "prepare the database" with "start serving traffic" in the same code path, and makes it harder to run migrations independently of starting the app (e.g. as a CI step before a real deploy).

**Tradeoffs.** Every container restart re-runs `alembic upgrade head`, which is wasted work once the schema is stable (a fast no-op query against `alembic_version`, not meaningfully slow, but not zero either). Acceptable at this scale; named here as the first thing to change (move to a dedicated migration step) if this became a real multi-instance deployment.

**Why.** This is the same "Must Have bar vs. production-grade version costs almost nothing extra" reasoning as ADR-003: a dedicated migration job is more correct for multi-instance production, but a single-container capstone gets 95% of the benefit (migrations always applied, never a manual step) for a few lines of shell script instead of a second Compose service and an orchestration dependency.


---

## ADR-015: Redis Budget Counters Are Warmed From Postgres At Startup

**Context.** ADR-003 established Redis as the fast-path counter for budget admission, with Postgres as durable truth, kept in sync by writing both on every completed request. That sync only covers requests processed *while the gateway is running*. A gateway restart combined with Redis losing its state (a Redis restart, a fresh container, `FLUSHALL`) leaves Redis's fast-path counter at 0 for a key that Postgres knows has already spent real money this month — the next admission check would see "no spend yet" and admit a request that should have been rejected, silently reopening a budget that was supposed to be exhausted.

**Decision.** At startup, after loading virtual keys and before the gateway accepts traffic, the lifespan handler reads each key's current-month spend from Postgres (`UsageRepositoryPort.get_current_spend`) and writes it into Redis (`RedisBudgetAdapter.set_current_spend`) if nonzero. This makes Redis's counter correct from the first request after every restart, not just eventually-correct as new requests trickle in and re-sync it.

**Alternatives Considered.**
- **Do nothing — let the counter re-converge from new traffic** — simplest, and technically self-heals as soon as enough new requests land to push the (now-wrong, too-low) Redis counter back past the budget. Rejected because "self-heals eventually" is exactly the gap that matters for a key like `budget-demo`, whose entire budget is smaller than one request — a single request during the drift window is enough to double-spend past an already-exhausted budget, defeating the reason that key exists in the seed data.
- **Read-through on every check (Postgres on Redis miss)** — correct, but reintroduces a Postgres round-trip into the hot admission path on every cold key, which is exactly the latency ADR-003 introduced Redis to avoid. A one-time startup pass costs nothing on the request path at all.

**Tradeoffs.** Startup does one Postgres read per seeded key before serving traffic — negligible at four keys, and still cheap at a realistic seed size (tens to low hundreds of keys); would need revisiting (e.g. paginated/batched warm-start) at a key count where this meaningfully delayed startup.

**Why.** This closes a real correctness gap in the overshoot policy ADR-002/ADR-003 already accepted: those ADRs document that *concurrent* admission may overshoot a budget by a bounded amount, which is a deliberate, accepted tradeoff. An *unbounded* reset-to-zero after a restart is a different, undocumented failure mode that this ADR closes, not a variant of the accepted one.


---

## ADR-016: Usage + Request Log Writes Merged into One Atomic, Non-Raising `AccountingPort`

**Context.** A post-implementation review of Milestone 2 found two related problems in the original design: (1) `UsageRepositoryPort.record_spend` and `RequestLogPort.record` ran as two independently-committed Postgres transactions for the same completed request, so a crash between them could leave spend recorded with no matching log row (or vice versa) — a gap that was never documented as an accepted tradeoff, unlike the Redis/Postgres sync gap ADR-003 does document. (2) Neither write was guarded in `ChatCompletionUseCase.execute`, so a Postgres hiccup *after* a successful provider call — meaning the caller already has a real, possibly-costly answer — turned into an unhandled exception and a `500` that threw that answer away.

**Decision.** `UsageRepositoryPort` and `RequestLogPort` are merged into one `AccountingPort` (`src/prism/application/ports.py`) with two write methods, `record_success` and `record_upstream_error`. The concrete implementation, `PostgresAccountingRepository` (`src/prism/infrastructure/db/repositories.py`), does the usage-aggregate increment and the request-log insert for `record_success` in **one Postgres session with one commit** — a single transaction, not two — and both write methods **catch every exception internally, log it, and increment `prism_accounting_write_failures_total` rather than raise**. `ChatCompletionUseCase.execute` calls them directly with no try/except of its own: the port's contract is "never raises," so the use case doesn't need to know accounting can fail, and stays free of logging/metrics I/O (ADR-007).

**Alternatives Considered.**
- **Keep two separate ports, add a try/except in the use case around each call** — smaller diff, but doesn't fix the atomicity gap (still two separate transactions), and puts logging/metrics-recording code directly in `application/`, which the rest of the codebase deliberately keeps free of I/O concerns.
- **A distributed/two-phase commit across the two writes** — solves atomicity without merging the ports, but is real complexity (a coordinator, failure modes of its own) for a problem that "do both writes in one session" already solves for free, since they're the same database.
- **Let the write methods raise, and have the use case decide whether to still return a result** — keeps the "never raises" contract out of the port, but means every future call site that touches `AccountingPort` has to remember to catch the exception and choose to return the result anyway; a contract enforced once at the port is safer than a convention every caller has to repeat.

**Tradeoffs.** The port is coarser-grained than "one port per table" — `AccountingPort` now knows about both the usage aggregate and the request log, rather than each being a separate, narrower interface. Accepted because they are, in practice, never written independently for a completed request — collapsing them reflects what they actually are (one atomic "record this completed transaction" action), not an artificial split. A caller can no longer tell, from the return value, whether the write actually landed — accepted deliberately: the use case has nothing useful to do differently either way, and the failure is fully observable via the metric and the log line instead.

**Why.** This is the same principle `HttpProviderAdapter` already applies to upstream calls and `RedisBudgetAdapter` already applies to the Redis fast-path sync: the adapter that owns a specific kind of I/O is responsible for deciding what "this failed" means and translating it into either a clean typed exception (when the caller needs to react) or a swallowed, observed failure (when the caller has already produced the real result and shouldn't lose it over a bookkeeping hiccup). Accounting writes are squarely the second case.


---

## ADR-017: Circuit Breaker Wraps Only Redis I/O, Never the Comparison Logic Around It

**Context.** The same review noticed that `RedisRateLimiterAdapter.admit` and `RedisBudgetAdapter.has_budget_remaining` originally passed a closure to `CircuitBreaker.call` that did *both* the Redis call *and* the business comparison (`count <= requests_per_minute`, `spent_usd < monthly_budget_usd`). `CircuitBreaker.call` catches `except Exception` to decide whether to count a failure — so a bug in the comparison itself (not a Redis problem at all) would be indistinguishable, to the breaker, from Redis being down. Because the rate limiter and budget checker deliberately **share one breaker instance** (ADR-012 — "is Redis reachable" is one fact, not two), a bug in one adapter's comparison logic could wrongly trip the shared breaker and degrade the *other* check too, for a reason that has nothing to do with Redis.

**Decision.** Each adapter's breaker-wrapped closure now does *only* the Redis I/O and returns the raw value (the incremented count, the raw stored string). The comparison against the caller's actual limit/budget happens **after** `breaker.call` returns, outside the try/except that maps Redis failures to the fail-open/fail-closed policy. A bug in the comparison now surfaces as a normal exception from `admit`/`has_budget_remaining` (ultimately a `500` via the app's generic handler) rather than being silently absorbed into "Redis must be down."

**Alternatives Considered.**
- **Give each adapter its own breaker instead of sharing one** — would contain the blast radius of this specific bug, but gives up the reasoning behind ADR-012's shared breaker (one Redis, one fact about its health) for a problem that's better solved by not miscategorizing non-Redis exceptions as Redis failures in the first place.
- **Catch only `redis.RedisError`/`OSError` inside the closure itself, before the breaker sees it** — functionally similar, but would mean re-implementing part of the breaker's own failure-classification inside every closure instead of just keeping non-I/O logic out of the closure entirely; the chosen fix is simpler and the closure boundary already exists for free.

**Tradeoffs.** None of real substance — this is a strictly more correct scoping of what the breaker is allowed to see, with no loss of functionality; the only "cost" is the small extra step of returning a raw value from the closure and comparing it afterward, once per adapter.

**Why.** A circuit breaker should answer exactly one question — "is this specific dependency call likely to fail again right now" — and nothing else. The moment its wrapped closure does anything beyond the dependency call itself, its failure count stops being a reliable signal about that dependency, which is the only thing that makes tripping it (and sharing it across two checks) a sound idea in the first place.


---

## ADR-018: Retry/Failover Classification, Retry Orchestration Placement, and the Streaming Commit Point

**Context.** Milestone 3 needs three things that all upstream-failure
handling: retry transient errors with backoff, fail over to the next model in an
alias's fallback chain, and stream SSE responses without ever splicing two
providers' partial output together. `PRISM_PROBLEM_STATEMENT.md` §Avoid These
Mistakes is explicit that a stream that fails mid-way must not silently restart on
another provider. Three separate design questions had to be answered together,
because getting any one wrong breaks the others: *which* failures are worth
retrying versus failing over immediately, *where* the retry/failover decision
lives architecturally, and *what exactly* "mid-stream" means for a stream that
hasn't sent any bytes to the real client yet.

**Decision.**

1. **Status-aware retry classification.** `HttpProviderAdapter` sets
   `UpstreamError.retryable` per failure, not uniformly: a timeout, a connection
   error, or a plain HTTP 500 are `retryable=True` (worth one more attempt against
   the *same* provider); an HTTP 429 (rate-limited) or 502/503/504
   (down/unavailable) is `retryable=False` (move to the next candidate in the
   fallback chain immediately); a malformed response (bad JSON, missing
   `choices`/`usage`) is also `retryable=False` (a data problem, not a transient
   one). This isn't an arbitrary split — the mock provider pack conveniently uses
   distinct status codes per failure-injection mode (`down` → 503, `rate_limited`
   → 429, `fail_rate` → plain 500s), so the classification lines up exactly with
   what each mode is meant to simulate: "flaky" is worth retrying, "down" and
   "rate-limited" are the provider explicitly saying "don't bother right now."

2. **Retry + failover orchestration lives in `ChatCompletionUseCase`
   (application layer), not `HttpProviderAdapter` (infrastructure).** *Which*
   provider to try and *how many times* is a policy decision this project wants
   testable against fakes with no real HTTP and no real timers (`tests/unit/
   test_chat_completion_use_case.py`, `tests/unit/test_streaming.py`) — the same
   reasoning ADR-007 already applies everywhere else. The adapter's only job is to
   make one call and classify its own failure; it has no notion of a fallback
   chain or a retry budget.

3. **The streaming commit point is "the first chunk successfully pulled from a
   candidate," not "the HTTP connection opened."** `ChatCompletionUseCase` splits
   into `prepare_stream` (runs allowlist/rate-limit/budget, then walks the same
   retry/failover chain as the non-streaming path, except one "attempt" means
   opening `ProviderPort.stream_complete` and pulling exactly one chunk from it)
   and `forward_stream` (re-serializes that already-peeked chunk plus the rest of
   the same generator as SSE, and owns the accounting write). Before the first
   chunk arrives, nothing has reached the real client — a failure there is
   retry/failover-eligible exactly like the non-streaming path, and if every
   candidate is exhausted, the caller gets a normal JSON 502
   (`docs/API_CONTRACT.md`'s `upstream_error`), not a half-open SSE connection.
   After the first chunk, `forward_stream` treats *any* exception from pulling a
   later chunk as terminal: it emits one closing SSE event,
   `data: {"error": {"message": ..., "type": "upstream_error", "code":
   "upstream_error"}}\n\n`, and ends the stream **without** `data: [DONE]` — a
   client that only checks for `[DONE]` to confirm success will not mistake a
   truncated stream for a clean one. Retry/failover is never re-entered at this
   point, by construction: `forward_stream` has no reference to the fallback
   chain at all, only to the one generator it already committed to.

**Alternatives Considered.**
- **Retry every failure type uniformly before failing over** — simpler to state,
  but wastes the entire backoff budget (up to `initial_backoff_ms *
  backoff_multiplier^(max_attempts-2)`, summed across attempts) retrying a
  provider that has already explicitly signaled "I'm down" or "back off," slowing
  down exactly the demo scenario (`docs/IMPLEMENTATION_GUIDE.md` Scenario 4) this
  feature is graded on.
- **Never retry, always fail over on the first sign of trouble** — fails to
  satisfy "retry transient errors with exponential backoff"
  (`PRISM_PROBLEM_STATEMENT.md` §5) at all, and burns through a multi-provider
  chain for blips that a single retry would have absorbed.
  A distinct exception type for mid-stream failures (e.g., a separate
  `MidStreamUpstreamError`) instead of using the peeked-first-chunk *position* as
  the signal — functionally equivalent, but requires `HttpProviderAdapter` to
  track "have I yielded anything yet" itself, duplicating a fact the use case
  already knows for free by virtue of which method call (`__anext__` on the first
  pull vs. inside `async for` in `forward_stream`) is in progress. Keeping the
  adapter unaware of "commit state" is simpler and keeps that concept where the
  streaming split already lives.
- **Abrupt connection close on mid-stream failure, no error event** — simpler,
  but leaves the client to infer failure from a truncated stream instead of being
  told explicitly; weaker error-handling story for a gateway whose whole job is
  graceful degradation.

**Tradeoffs.** The retry budget is spent *per candidate*, not once across the
whole chain — a `max_attempts=3` policy against a 2-candidate chain can take up
to 6 total upstream attempts before giving up, which is more real latency in the
worst case than a "retry once, globally" policy, in exchange for actually
absorbing transient blips instead of failing over on the first hiccup.
`ChatCompletionUseCase.execute` and `.prepare_stream` share the same
chain-walking *shape* but not the same code (two similar ~20-line loops rather
than one generic higher-order abstraction) — deliberate, because unifying "return
a value" and "peek an async generator, then hand off the rest" behind one
abstraction would have cost more in indirection than the duplication it removed.

**Why.** This is the same "match the policy to what's actually at stake" pattern
ADR-012 already used for Redis's fail-open/fail-closed split: a retry decision
should be driven by what the failure actually signals about the *specific*
provider right now, not applied as one blanket rule regardless of signal. And the
streaming split is the concrete mechanism, not just a stated policy, for
`PRISM_PROBLEM_STATEMENT.md`'s "do not silently splice two providers' outputs" —
by the time any retry/failover logic could even run again, `forward_stream`
no longer has the chain in scope to splice from.


---

## ADR-019: Milestone 3 Hardening Pass — Streaming Error Disclosure, Connection Cleanup, and Retry-Policy Validation

**Context.** A self-review of the Milestone 3 implementation, done the same way as Milestone 2's (ADR-016/ADR-017), found real gaps between what ADR-018 documented and what the code actually did — not in the retry/failover *decision* logic itself (that held up), but in the streaming plumbing built around it.

**Decision.** Four fixes, in order of severity:

1. **`forward_stream`'s mid-stream SSE error no longer sends `str(exc)` to the client.** It previously did — for an `UpstreamError`, that string contains the internal provider base URL (e.g. `http://mock-alpha:9001/v1/chat/completions`) and up to 200 raw characters of the upstream's own error body, handed straight to an untrusted caller. This directly contradicted the precedent `error_handlers.py`'s non-streaming `UpstreamError` handler already set — a fixed, generic client-facing message, with `str(exc)` going to `logger.warning` only — which the streaming path's hand-rolled SSE error event had simply never been made to match. Fixed by sending the same generic message both paths now share.

2. **`forward_stream` now guarantees `handle.remaining.aclose()` on every exit path**, via a `try/finally` wrapping the whole generator body. Previously, a real client disconnecting mid-stream arrives as `GeneratorExit` — a `BaseException`, not caught by `except Exception` — which unwound `forward_stream`'s frame without ever explicitly closing the still-open upstream `httpx` streaming connection held in `handle.remaining`. Cleanup was left to Python's async-generator garbage-collection finalizer: real, but non-deterministic, and a real risk of connection-pool pressure under a load test or demo where clients time out or cancel requests. `ProviderPort.stream_complete` and `StreamHandle.remaining` are now typed `AsyncGenerator` rather than the narrower `AsyncIterator`, specifically because `.aclose()` is no longer optional — every implementation (the real adapter, every test fake) already was an async generator function, so this is a type-accuracy fix, not a behavior change to any implementation.
3. **The cost-computation/accounting tail of `forward_stream` is now inside the same `try/except` as the chunk-forwarding loop**, not after it. Previously, an exception from `price_for_model`/`compute_cost`/the accounting calls — after real content had already streamed to the client — was not caught by the mid-stream safety net at all, so it would have crashed the SSE generator with an unhandled exception instead of degrading gracefully, undermining the one guarantee this whole feature exists to make.
4. **`RetryPolicy` validates its own invariants in `__post_init__`**, matching the pattern `Usage`/`Cost` already use in `domain/value_objects.py`. Previously, only `seed_data.py`'s JSON loader checked `max_attempts >= 1` — a `RetryPolicy` constructed any other way with `max_attempts=0` would make `_call_with_resilience`'s `range(1, 1)` loop skip every candidate without a single provider call, hitting an `assert last_exc is not None` (an `AssertionError`, not a documented error type) instead of failing cleanly.

Two smaller fixes rode along: `route_reason` now accumulates every abandoned candidate's failure in a chain, not just the immediately-preceding one (invisible today — both seeded aliases have exactly one fallback — but a real gap the moment a chain grows to 2+ fallbacks); and streaming sessions are now recorded in their own `prism_upstream_stream_duration_seconds` histogram rather than sharing `prism_upstream_duration_seconds` with non-streaming request/response latency, two distributions that don't belong under the same buckets.

**Alternatives Considered.**
- **Leave the mid-stream error message as `str(exc)` and rely on the admin plane being the only consumer** — rejected outright: the data-plane response is what an arbitrary application caller sees, not an admin, and the existing non-streaming precedent already establishes that this information belongs in the log, not the response.
- **Rely on garbage collection for connection cleanup, document it as an accepted gap** — rejected because it's cheap to fix properly (`try/finally` plus a type annotation correction) and "sometimes leaks connections until GC gets around to it" isn't the kind of thing worth accepting when the fix is this small.
- **Catch the tail failure with a second, separate `except` block instead of moving the tail inside the existing `try`** — works, but duplicates the entire error-response/logging block for no benefit; one `except` covering both failure sources is simpler and was already correct for the first one.

**Tradeoffs.** None of real substance for 1–4: these are strictly more correct versions of what ADR-018 already intended, not new tradeoffs. The `route_reason` and metric changes have the same "more precise, no functional cost" character.

**Why.** This is the same discipline Milestone 2's hardening pass (ADR-016/ADR-017) already established for this project: shipping a feature and then deliberately re-reading it looking for the gap between "what the design doc says" and "what the code actually does under an edge case" — client disconnect, a downstream config error, a value object constructed outside its one validated entry point — catches exactly the class of bug that a happy-path test suite doesn't, because none of Milestone 3's original tests simulated a client disconnecting or closing a generator early.


---

## ADR-020: Semantic Cache Vector Storage — Plain Postgres Array, Not `pgvector`

**Context.** ADR-004 deferred this explicitly: "the vector *storage* mechanism... is a separate, deliberately deferred decision... once we know the realistic cache size and query pattern." Milestone 4 is where that has to be resolved.

**Decision.** Cache embeddings are stored as a plain `ARRAY(Float)` column on a new `cache_entries` table (`src/prism/infrastructure/db/models.py`), indexed on `(virtual_key, alias)`. A lookup fetches every candidate for that exact pair (`PostgresCacheRepository.candidates`) and computes cosine similarity against each one in Python (`CacheDecisionService.best_match`, `domain/cache.cosine_similarity`) — a full per-key scan, not an approximate-nearest-neighbor index. No `pgvector` extension, no vector-specific Postgres image.

This is adequate at this scale, specifically, because the cache is scoped per `(virtual_key, alias)` by construction (ADR-021) — every lookup's candidate set is bounded by how many distinct prompts *that one key* has asked *that one tier*, not the size of the whole cache table. For the seeded tenants and any realistic single-gateway-instance demo or load test, that is a handful to a few dozen rows, not the tens-of-thousands-to-millions where a linear scan's `O(n)` cost would actually compete with an index's `O(log n)`. Reaching for `pgvector` here would be optimizing a query that isn't slow, at the cost of a real infrastructure change (a different Postgres image, a new extension, a new migration, a new index-tuning surface) that doesn't pay for itself yet.

**Alternatives Considered.**
- **`pgvector`** — the correct answer once cache size per key genuinely grows into the range where a linear scan shows up in a latency graph. Rejected *for now*, not rejected permanently — see the upgrade path below.
- **A dedicated in-process or Redis vector index** (e.g. an in-memory approximate-nearest-neighbor structure, rebuilt or updated per key) — adds real complexity (index maintenance, eviction, a new failure mode if it drifts from Postgres's durable rows) for the same reason `pgvector` is premature: there's no query-latency problem yet to justify it.

**Tradeoffs.** This does not scale past a few thousand entries per `(virtual_key, alias)` pair without a full-scan cost showing up — a real, named limit, not an accident. If a key's cache genuinely grows that large (a very high-traffic, long-lived tenant with a low eviction/TTL policy — none of which this milestone implements yet, see `docs/DATA_MODEL.md` §Cache Entry's "Good To Have: ttl/expires_at"), the fix is `pgvector`: add the extension, add a vector column and an ANN index (e.g. HNSW), and swap `PostgresCacheRepository`'s query — the `CachePort` interface (`candidates`/`store`/`record_hit`) doesn't need to change at all, only its implementation, which is exactly the payoff ADR-007's ports-and-adapters layering is supposed to provide for a decision like this.

**Why.** This is the same "match the infrastructure to the actual, current scale" reasoning ADR-002 already used for Postgres-over-SQLite (a real technique demonstrated, not over-built for a problem that doesn't exist here) — applied in the opposite direction: adding infrastructure (`pgvector`) *is* the over-build here, because the scale that would justify it doesn't exist yet, and the interface is already shaped so adding it later is additive, not a rewrite.


---

## ADR-021: Semantic Cache Key Scope, Cache Namespace, and the Streaming Exclusion

**Context.** Three related, must-be-documented choices for the semantic cache (`PRISM_PROBLEM_STATEMENT.md` §7, `docs/DATA_MODEL.md` §Cache Entry, the FAQ in `docs/IMPLEMENTATION_GUIDE.md`): what text represents "this conversation" for matching purposes, what a cache entry is namespaced by, and how a cache hit interacts with a streaming request.

**Decision.**
1. **Match on the last user message only**, not the full conversation. `domain/cache.last_user_message` extracts it; that string is both embedded for the cache lookup and stored alongside the entry (`CacheEntry.prompt_text`) for admin/debug readability. Correctly hits the graded single-turn paraphrase pairs (`req_cache_a1`/`a2`, `b1`/`b2`). Documented tradeoff: two conversations sharing an identical last message but different prior context could theoretically share a cache entry — `req_multiturn` in `data/sample_requests.jsonl` exists specifically to name this tradeoff, not to grade a specific alternative choice.
2. **A cache entry is namespaced by `(virtual_key, alias)`, where `alias` is the resolved *tier* (`fast`/`smart`), not the physical provider/model that happened to answer.** A literal `fast` request and an `auto` request that classifies to `fast` share a cache entry; failover to a different provider for the same tier doesn't fragment the cache. `ChatCompletionUseCase._resolve_target` (which turns `"auto"` into a concrete tier, ADR-022) always runs *before* the cache lookup, so caching never has to know whether classification happened.
3. **Streaming requests skip the cache entirely** — no lookup, no store. `ChatCompletionUseCase.prepare_stream`/`forward_stream` never call `EmbeddingPort`/`CachePort`/`CacheDecisionService` at all. Simplest of the two Must-Have-acceptable options named in `docs/IMPLEMENTATION_GUIDE.md`'s FAQ ("replay the cached response as a single SSE chunk... or skip the cache for streaming requests entirely").

**Alternatives Considered.**
- **Full message array as the cache key** — safer against the cross-context false-hit named above, but the graded paraphrase pairs are worded differently enough that even small differences in surrounding context (a system prompt, prior turns) would very plausibly drop below any reasonable similarity threshold, directly risking the one behavior that's actually graded. Rejected in favor of the option that provably satisfies the graded requirement.
- **Namespace cache entries by the resolved provider/model instead of the tier alias** — technically simpler (one less layer of indirection) but means a mid-outage failover from `alpha-small` to `beta-small` fragments the cache into two effectively-identical-content pools, and a cache warmed under `fast` would never be visible to `auto`-classified-simple traffic even though both concepts mean "the caller wants the cheap tier's answer."
- **Replay a cache hit as a single SSE chunk for streaming requests** — also acceptable per the FAQ, and a reasonable Good-to-Have upgrade (a Milestone 6 candidate already tracks "replayed as proper SSE streams" as a stretch item for a *real* embedding-backed cache upgrade). Deferred because it adds a second response-construction path for marginal benefit at Must Have.

**Tradeoffs.** The documented multi-turn false-hit risk (point 1) is real, not hypothetical, and named here rather than discovered later. Streaming traffic gets zero cache benefit even for an otherwise-identical repeated prompt — acceptable because the graded cache-hit demo scenario (`docs/IMPLEMENTATION_GUIDE.md` Scenario 1) is explicitly non-streaming.

**Why.** All three choices optimize for the same thing: making the graded behavior (`req_cache_a1`/`a2`/`b1`/`b2` hit, `req_cache_a3` doesn't, no cross-tenant leak) provably correct with the simplest mechanism, rather than a more general mechanism that risks not actually satisfying the specific, graded cases.


---

## ADR-022: `auto` Router Classification — Embedding Similarity to Hand-Authored Examples

**Context.** ADR-004's other deferred decision: how the `auto` alias decides `fast` vs. `smart`. `data/routing_eval.jsonl`'s labels are eval-only (`docs/DATA_MODEL.md` §Source Data Files: "do not use the labels inside your routing logic") — a labeled-example classifier needs its own, separately authored training examples.

**Decision.** `data/routing_examples.jsonl` (new, documented dataset extension per `PRISM_PROBLEM_STATEMENT.md`'s "you may extend the dataset, but you must document any added data"): 40 hand-authored `{"prompt", "tier"}` examples (20 `simple`, 20 `complex`), written without consulting `routing_eval.jsonl`'s specific prompts, but deliberately covering the *same trap shapes* it warns about — long-but-trivial lookups/extractions labeled `simple`, short-but-hard proofs/debugging/estimation labeled `complex` — so the classifier learns the pattern, not memorized answers. `RoutingService` embeds all 40 once at startup, and classifies a new prompt via a k-nearest-neighbor majority vote (`k=5`, odd so a two-way vote can't tie) using the same `cosine_similarity` function the semantic cache uses. The winning `simple`/`complex` label maps to a concrete alias through the existing `AutoRouteConfig.simple_tier`/`complex_tier` (parsed since Milestone 1, unused until now) — the labeled examples are deliberately decoupled from literal alias names, so a future rename of `fast`/`smart` wouldn't touch `data/routing_examples.jsonl` at all.

Wiring: `ChatCompletionUseCase._resolve_target` turns `"auto"` into a concrete alias *before* the retry/failover chain (`execute`) or the streaming commit point (`prepare_stream`) ever sees it — both Milestone 3 code paths keep working against a plain alias string, unaware classification happened. Every decision is logged via the standard logger (`auto_route_decision alias=... reason=...`) in addition to `RequestLogEntry.route_reason`, so it's observable today even though the admin `/admin/logs` API is Milestone 5.

**Alternatives Considered.**
- **A small LLM judge** — explicitly unusable with the mock providers (`docs/IMPLEMENTATION_GUIDE.md` FAQ: "the mocks return canned text, so they cannot classify"), and adding a real hosted or local (Ollama) model just for classification would break the "fully offline, zero external dependency" demo property this project has held since ADR-004.
- **Engineered heuristics** (question type, imperative verbs, reasoning markers, code presence, length as one signal among several) — legitimate and explicitly sanctioned, fully interpretable, no embedding dependency for this part specifically. Rejected in favor of reusing the embedding infrastructure the cache already requires: net-zero marginal cost for a second AI-in-the-hot-path decision, and a better fit for this project's own "the gateway makes AI decisions in the hot path" premise than a hand-tuned scoring formula.
- **Majority-of-1 (nearest neighbor only, `k=1`)** — simpler, but far more sensitive to any single mislabeled or ambiguous example; `k=5` trades a small amount of latency (5 comparisons instead of 1, still trivial against 40 embedded examples) for materially more robust voting.

**Tradeoffs.** Classification quality is only as good as the 40 hand-authored examples' coverage — a genuinely novel prompt shape neither the examples nor their trap categories anticipated could still be misclassified. Measured, not assumed: `scripts/routing_eval.py` reports real accuracy against `data/routing_eval.jsonl` (see `docs/VERIFICATION_REPORT.md` §3 for the actual number).

**Why.** This is the same "share infrastructure that's already being built" reasoning that put the cache and the router in one milestone: both need an embedding model, `cosine_similarity`, and a labeled-comparison pattern, and building the auto router's classifier as a second consumer of that same machinery is close to free once the cache already justified it.


---

## ADR-023: Embedding Model Selection — `paraphrase-MiniLM-L6-v2`, and the Documented `req_cache_b1`/`b2` Gap

**Context.** ADR-004 committed to a local `sentence-transformers` model but left the specific model unnamed. Before wiring the cache end-to-end, the actual empirical question — does *some* off-the-shelf model's cosine similarity correctly separate `req_cache_a1`/`a2` (must hit) and `req_cache_a3` (must not hit) from `req_cache_b1`/`b2` (a second, differently-worded paraphrase pair) — needed a real answer, not an assumption.

**Decision.** `paraphrase-MiniLM-L6-v2` (`settings.embedding_model_name`), chosen after empirically testing eight scoring approaches (seven `sentence-transformers` bi-encoders plus one purpose-built paraphrase cross-encoder) against the exact provided sentences:

| Approach | a1↔a2 (want HIT) | a1↔a3 (want MISS) | b1↔b2 (want HIT) |
|---|---|---|---|
| all-MiniLM-L6-v2 | 0.951 | 0.757 | 0.701 |
| all-MiniLM-L12-v2 | 0.940 | 0.736 | 0.716 |
| multi-qa-MiniLM-L6-cos-v1 | 0.948 | 0.712 | 0.613 |
| all-mpnet-base-v2 | 0.918 | 0.807 | 0.754 |
| **paraphrase-MiniLM-L6-v2 (chosen)** | **0.940** | **0.696** | 0.664 |
| paraphrase-mpnet-base-v2 | 0.936 | 0.794 | 0.760 |
| cross-encoder/quora-distilroberta-base | 0.963 | 0.062 | 0.0005 |

The chosen model is the only one where the *existing, unmodified seed thresholds* (`data/seed_keys.json`: `search`=0.92, `free-tier`=0.85) already sit strictly between `a1↔a3` (0.696) and `a1↔a2` (0.940) — no threshold retuning was needed for the graded, explicitly-qualifying pair (`docs/IMPLEMENTATION_GUIDE.md` FAQ: "The paraphrase pair req_cache_a1/req_cache_a2 should hit; the near-miss req_cache_a3... should not. If your matcher achieves that, it qualifies.").

The `req_cache_b1`/`b2` finding: for all eight approaches tried, `b1↔b2` scored *lower* than `a1↔a3` — the reverse of what a single threshold needs (a1/a3 is lexically near-identical, "How do I reset my X on the dashboard?", which every general-purpose model over-weights relative to true semantic equivalence; b1/b2 is a genuine free paraphrase with almost no shared words, which these models under-score). No threshold value can simultaneously admit `b1/b2` and reject `a1/a3` with any of the eight approaches tested. `tests/integration_infra/test_semantic_cache_real_embeddings.py::test_documented_gap_pair_b_does_not_clear_the_pair_a_threshold` encodes this as a deliberate, named assertion — not a silent gap — against the real chosen model.

**Alternatives Considered.**
- **Keep searching for a model or technique that separates both pairs** — a combined lexical-penalty heuristic, further cross-encoders, or a fine-tuned domain model might do better, but 8/8 tries showing the identical structural pattern (a1/a3 > b1/b2) is strong evidence this isn't a per-model fluke; diminishing returns against remaining project time.
- **Retune per-key thresholds so each pair "passes" on a different key** (e.g. a very low threshold on one key demoed only with the B pair) — rejected as not a real fix: it doesn't change the underlying similarity ordering, just picks which test case is shown against which cherry-picked configuration, which is closer to gaming a demo than solving the actual matching problem.

**Tradeoffs.** `req_cache_b1`/`b2` will not hit with this configuration, honestly and by design — a real, bounded gap, not an oversight. `docs/IMPLEMENTATION_GUIDE.md`'s own FAQ scopes the hard qualifying bar to the A pair specifically, so this is a documented shortfall on bonus coverage, not the graded requirement.

**Why.** This project already has a stated principle — "if my implementation has flaws, point them out" (`CLAUDE.md`) — and a precedent for it (`auto`'s own "graded on... explaining your misses" framing, `PRISM_PROBLEM_STATEMENT.md` §FAQ). Presenting real, reproducible numbers for a genuine limitation is a stronger artifact than either quietly shipping a fragile-but-passing threshold or spending unbounded further time chasing a model that might not exist among freely available options.


---

## ADR-024: Milestone 4 Hardening Pass — Cache Lookup Resilience, k-NN Tie Safety, and the Budget-Before-Cache Ordering

**Context.** A self-review of the Milestone 4 implementation, done the same way as Milestones 2 and 3's (ADR-016/017, ADR-018/019) — re-reading the shipped code specifically looking for the gap between what the design docs claim and what the code does under an edge case.

**Decision.** Four findings, three fixed, one deliberately left as-is and documented instead:

1. **Cache *lookup* failures no longer crash the request.** `ChatCompletionUseCase.execute` previously called `EmbeddingPort.embed` and `CachePort.candidates` with no exception handling — a transient embedding-model or Postgres hiccup on the cache's *read* side turned an otherwise-servable request into a `500`, which is inconsistent with every other best-effort I/O path in this codebase (`AccountingPort`, and even `CachePort`'s own *write* side, `store`/`record_hit`, already catch their own failures per ADR-016/ADR-020). Fixed: the lookup is now wrapped in `try`/`except Exception`, logs a warning, and falls through to ordinary cache-miss behavior — the request still gets a real answer from the provider, exactly as if the key had caching disabled for this one request. A new counter, `prism_cache_lookup_failures_total`, makes this degradation observable (recorded in `api/`, via a new `ChatCompletionResult.cache_lookup_failed` field, same convention as `prism_fallback_total`/`prism_cache_lookups_total` — ADR-007's "use case stays free of metrics I/O" holds here too).
2. **`RoutingService`'s "odd k avoids ties" claim is now actually always true.** `self._k = min(k, len(examples))` could silently turn an odd `k` into an even effective one (e.g. `k=6` clamped against 6 examples), reopening the tie the odd default exists to prevent — resolved only by an undocumented "ties favor simple" fallback. Fixed: the clamp now steps down to the nearest odd value (`clamped - 1 if clamped % 2 == 0 else clamped`), with `k < 1` rejected at construction so the arithmetic can't go negative.
3. **`prism_accounting_write_failures_total` no longer covers cache writes it was never named for.** `PostgresCacheRepository.store`/`record_hit` were incrementing `ACCOUNTING_WRITE_FAILURES_TOTAL{path="cache_store"/"cache_hit"}` — a counter whose own `HELP` text specifically describes "Postgres accounting writes (usage + request log)," which a cache write is not. Fixed: a new, accurately-scoped `prism_cache_write_failures_total{path="store"/"record_hit"}` counter.
4. **A budget-exhausted key still can't get a cache hit that would cost it nothing — left as-is, now a named decision instead of an unexamined one.** `_admit_or_raise` checks budget before the cache lookup ever runs, an ordering `docs/architecture.md` fixed back in Milestone 0, before caching existed. Reconsidered here and kept: admission checks (allowlist, rate limit, budget) are a single, uniform gate a request either clears or doesn't — special-casing "but this particular request would have been free" would mean the budget check can no longer answer its question (may this key spend more this month) without first doing cache-lookup work, coupling two checks that are cleanly independent today. The cost is real but bounded: a key that's already fully exhausted its budget is, definitionally, a key that's about to stop being served regardless; losing a handful of would-be-free cache hits at that boundary is a small, acceptable price for keeping the admission chain a strict, cache-independent gate.

**Alternatives Considered.** For the kept-as-is point (finding 4):
- **Move the cache lookup before the budget check** — would let a budget-exhausted key still get free cache hits, but makes the budget check's own cost model harder to reason about (does an embedding call now happen before we even know if this tenant is allowed to spend anything?), and touches an ordering multiple Milestone 2/3 tests already assert on.
- **Special-case: run the cache lookup first, and only enforce budget on an actual miss** — closer to "right" in spirit, but adds a second code path through `_admit_or_raise`-adjacent logic specifically to special-case free responses, for a benefit (serving a $0 response to an over-budget key) that's marginal next to the complexity of threading a "budget check, but only sometimes" rule through the fixed check order every other rejection type relies on.

**Tradeoffs.** None of substance for findings 1–3 — strictly more correct versions of what ADR-020/ADR-022 already intended. Finding 4 keeps a real, small user-facing rough edge (an exhausted-budget key never sees a free cache hit) in exchange for not complicating the one thing this project has kept deliberately simple since Milestone 2: a single, ordered, cache-independent admission gate.

**Why.** Same discipline as ADR-016/017/018/019: not every finding from a self-review should become a code change — some are legitimate design tradeoffs where the *existing* behavior turns out to already be defensible once actually examined, and the right fix is naming that examination and its reasoning, not changing behavior just because a review noticed it.


---

## ADR-025: Admin Reporting Queries — Concrete Repository Methods, Not a New Port

**Context.** Milestone 5 needs three read-only admin endpoints (`docs/API_CONTRACT.md` §4–6):
usage summary by key, recent request logs, and cache hit/miss stats. All three read tables
(`usage_records`, `request_log`) that `PostgresAccountingRepository` already owns a
`session_factory` for.

**Decision.** The three query methods (`usage_summary`, `list_request_logs`, `cache_stats`) are
added directly to `PostgresAccountingRepository` as plain methods — not declared on a new
`Protocol` port in `application/ports.py`, and not routed through `ChatCompletionUseCase`. Cache
hit/miss stats are computed from `request_log.cache` (a `hit`/`miss` column present on every
completed row), not from `cache_entries` — that table only ever stores rows for successful cache
*candidates* and has no row at all for a miss, so it cannot answer "what fraction of requests were
cache hits" on its own.

**Alternatives Considered.**
- **A new `AdminReportingPort` Protocol**, mirroring `ProviderPort`/`CachePort`/etc. — would keep
  perfect symmetry with the rest of `application/ports.py`, but every existing port in this codebase
  exists because `ChatCompletionUseCase` needs to call it through a swappable interface for unit
  testing without I/O (`application/ports.py`'s own docstring). Admin reporting never flows through
  that use case — it's a directly-invoked read from a router. Adding a port with exactly one
  concrete implementation and no use-case-level caller would be layering for its own sake.
- **Compute cache stats from `cache_entries.hit_count`** — undercounts by definition: it can report
  total hits but has structurally no denominator (no stored "miss" rows), so a hit *rate* isn't
  derivable from it at all.

**Tradeoffs.** Admin/dashboard-reporting code now depends on a concrete infrastructure class
(`PostgresAccountingRepository`) rather than an abstract port. Tests substitute a duck-typed fake
via FastAPI's dependency-override mechanism instead of a `Protocol`-typed one — no different in
practice, since Python doesn't enforce `Protocol` conformance at the override site either way.

**Why.** Ports in this codebase mark a specific promise: "the use case can run against a fake with
no I/O." Reporting queries make no such promise to anything — they're read once, by one router,
for a human to look at. Naming that difference (write path needs a port, read-only reporting
doesn't) keeps `application/ports.py` meaning what it already means, rather than diluting it into
"every repository method, regardless of caller."


---

## ADR-026: Self-Service Accounts, Key Ownership, and Two Separate Auth Models

**Context.** The Milestone 5 UI expansion pulls Milestone 6's "key management
APIs" item forward, reframed as **self-service**: a visitor registers an account, gets an
auto-provisioned virtual key, and can create/rotate/disable further keys from a dashboard — on top
of the marketing site built from `prism_sketch_mockups.html`. This needs a real, if minimal, account
system that didn't exist before: `data/seed_keys.json`'s four tenants have never had a login, only a
bearer key.

**Decision.**
1. **A new `accounts` table; `virtual_keys.account_id` is a nullable FK.** One account owns zero or
   more virtual keys directly — no organization/team-membership layer above that. The four seeded
   tenants keep `account_id = NULL` permanently: they are admin-provisioned demo data, not
   self-registered users, and every dashboard query filters `WHERE account_id = :account_id`, so
   this exclusion needs no special-casing anywhere.
2. **Two deliberately separate auth mechanisms**, not one unified login: the admin plane keeps
   ADR-009's single static bearer token (one operator, one shared secret), now also settable via a
   session after a one-time `/admin/login` form post (ADR-009's addendum) so the token needn't live
   in the console's URL. The tenant plane is per-account email + bcrypt-hashed password with a
   signed session cookie (Starlette `SessionMiddleware` + `itsdangerous`) — many self-service users,
   real per-account credentials, no shared secret. Merging these would either weaken the admin
   plane's deliberate simplicity or force real per-user accounts onto what is, by design, a
   single-operator console.
3. **A newly created key is written to Postgres *and* directly into the in-process
   `app.state.virtual_keys` dict** at creation time, so it authenticates on the data plane
   immediately — no gateway restart required. This is a direct extension of the existing
   single-gateway-instance assumption the in-memory hot-path dict and the fixed-window rate limiter
   already make (ADR-003): a key created on one instance would not be visible to a second instance
   without a shared cache, which is the same class of limitation already accepted and documented for
   rate limiting, not a new one.
4. **Rotating a key issues a brand-new key value and disables the old one**, rather than mutating
   the existing key's secret in place. Matches how real API platforms rotate credentials (the old
   identifier simply stops working) and avoids the harder problem of safely swapping a value that is
   also a primary key referenced by `usage_records`/`request_log`/`cache_entries` foreign keys.
5. **No email verification, password reset, CSRF protection on the HTML forms, or login-attempt
   rate limiting.** Named, accepted gaps for a capstone demo — recorded here and in the eventual
   verification report's Known Limitations, not silent omissions.
6. **The pricing page is static marketing copy only.** Every self-registered key gets the same
   default tier (small budget, `fast`+`smart` allowlist, cache enabled) regardless of which pricing
   card a visitor read — there is no billing system to enforce plan differences against, and
   building one is out of proportion to what this milestone is for.

**Alternatives Considered.**
- **Users-belong-to-organizations, many-to-many** — the more "enterprise-real" model, but it's the
  organization/team-hierarchy data model `PRISM_PROBLEM_STATEMENT.md` explicitly places at
  Stretch-tier; one account owning its own keys directly satisfies the mockup and the self-service
  demo story without that added modeling.
- **One unified login for both admins and tenants** (e.g., an `is_admin` flag on `accounts`) —
  rejected: it would mean either seeding a real admin *account* (contradicting "seeded tenants keep
  `account_id = NULL`, no passwords") or letting a self-registered visitor's account theoretically
  carry admin privileges, both worse than two small, independent mechanisms.
- **JWT instead of a signed session cookie** — no benefit here: every dashboard page is
  server-rendered and same-origin, so there's no cross-service token-passing problem for a JWT to
  solve; a signed cookie is simpler and needs no client-side token storage.

**Tradeoffs.** A capstone-appropriate auth system, not a production one — the named gaps in point 5
are real and would need addressing before this held real user data. The dual in-memory-dict +
Postgres write for new keys (point 3) is correct for one instance and documented as not
multi-instance-safe, mirroring ADR-003's own accepted scope.

**Why.** The goal of this expansion is a stronger portfolio artifact demonstrating a full,
coherent product surface — not a second, competing security model bolted onto the admin plane, and
not an accidentally-adopted org data model the spec itself defers to Stretch. Keeping the two auth
planes separate, and the account:key relationship as flat as the actual requirement (a dashboard
managing its own keys) needs, keeps this addition legible instead of turning into its own
mini-project.

