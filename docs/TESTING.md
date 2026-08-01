# Prism — Testing Methodology & Metrics

This is the companion to `docs/VERIFICATION_REPORT.md`. That report is the compliance artifact —
did the graded checks pass, here's the raw output. This document is the teaching artifact: *why*
the test suite is shaped the way it is, what each layer is actually designed to prove, how the
numbers were produced. Every number below was captured from a real run against this repository, not estimated.

## Table of Contents

- [The Testing Pyramid, As Actually Built](#the-testing-pyramid-as-actually-built)
- [Why Ports-and-Adapters Is What Makes This Pyramid Possible](#why-ports-and-adapters-is-what-makes-this-pyramid-possible)
- [Layer 1: Unit Tests](#layer-1-unit-tests)
- [Layer 2: Integration Tests](#layer-2-integration-tests)
- [Layer 3: Opt-In Real-Infrastructure Tests](#layer-3-opt-in-real-infrastructure-tests)
- [Layer 4: Black-Box Verification Scripts](#layer-4-black-box-verification-scripts)
- [Performance Benchmark: Throughput, Latency Percentiles, Cache Impact](#performance-benchmark-throughput-latency-percentiles-cache-impact)
- [Layer 5: Manual Failure Drill](#layer-5-manual-failure-drill)
- [A Real Bug Found and Fixed While Producing This Report](#a-real-bug-found-and-fixed-while-producing-this-report)
- [Full Metrics Summary](#full-metrics-summary)

## The Testing Pyramid, As Actually Built

```
                    ┌─────────────────────────┐
                    │  Manual failure drill    │  1 run, 4 scenarios, live
                    │  (down/slow/flaky/back)  │
                    ├─────────────────────────┤
                    │  Verification scripts    │  smoke / load / routing-eval
                    │  (black-box, over HTTP)  │  zero dependencies, real gateway
                    ├─────────────────────────┤
                    │  Opt-in real-infra tests │  14 tests, real Postgres/Redis/
                    │  (integration_infra)     │  embedding model
                    ├─────────────────────────┤
                    │  Integration tests       │  34 tests, real FastAPI app,
                    │  (integration/)          │  fakes behind every port
                    ├─────────────────────────┤
                    │  Unit tests (unit/)      │  99 tests, pure logic, zero I/O
                    └─────────────────────────┘
```

Each layer trades speed for realism, deliberately, moving up:

| Layer | Needs Docker? | Runtime | Catches |
|---|---|---|---|
| Unit | No | ~2s | Logic bugs in isolation — cost math, retry classification, cache decisions |
| Integration | No | ~15s | Wiring bugs — wrong status code, missing header, wrong dependency injected |
| Opt-in real-infra | Yes (Postgres/Redis) | ~25s | What a fake *cannot* prove — real concurrency, real constraint enforcement, real embedding behavior |
| Verification scripts | Yes (full stack) | seconds–minutes | Contract compliance and correctness under concurrent load, from outside the process entirely |
| Manual drill | Yes (full stack) | minutes | End-to-end behavior under a live, operator-triggered fault |

**133 tests run by default** (`uv run pytest`, no Docker required) in ~20 seconds — fast enough to
run on every save. **147 total** including the opt-in suite.

## Why Ports-and-Adapters Is What Makes This Pyramid Possible

The single architectural decision that makes 133 tests runnable with *zero* external dependencies
is `docs/decisions.md` ADR-007: every I/O dependency the core use case (`ChatCompletionUseCase`)
needs — calling a provider, checking a rate limit, checking a budget, writing accounting, embedding
a prompt, fetching cache candidates — is declared as a `Protocol` in `application/ports.py`, never a
concrete class. Production code satisfies that `Protocol` with a real adapter (`HttpProviderAdapter`,
`RedisRateLimiterAdapter`, `PostgresAccountingRepository`, ...). Tests satisfy the exact same
`Protocol` with an in-memory fake (`tests/fakes.py`) — same method signatures, same contract, just
no network, no disk, no wall-clock time.

```python
# application/ports.py — the interface the use case actually depends on
class RateLimiterPort(Protocol):
    async def admit(self, virtual_key: VirtualKey) -> bool: ...

# infrastructure/cache/rate_limiter.py — what production wires in
class RedisRateLimiterAdapter:
    async def admit(self, virtual_key): ...  # real Redis INCR/EXPIRE

# tests/fakes.py — what tests wire in
class FakeRateLimiterPort:
    async def admit(self, virtual_key): return self._admit  # a bool you set
```

This is a **dependency injection seam**, not a mocking library patching internals — `ChatCompletionUseCase.__init__` takes these ports as constructor arguments, so a test builds the use case with fakes directly, no `unittest.mock.patch` anywhere in the suite. That distinction matters for an interview answer: patching mocks internal implementation details and breaks when you refactor; constructor injection against a `Protocol` only breaks when the *contract* changes, which is exactly when you want a test to break.

The same seam extends to the whole app: `tests/integration/conftest.py`'s `client` fixture builds the *real* FastAPI app (`prism.api.app.create_app`) with an injectable lifespan that wires fakes into `app.state` instead of real Postgres/Redis/HTTP clients — so integration tests exercise real routers, real middleware, real error handlers, and only fake the I/O at the edge.

## Layer 1: Unit Tests

`tests/unit/` — 99 tests, no I/O, no Docker, run in ~2 seconds.

| File | Tests | What it proves |
|---|---|---|
| `test_chat_completion_use_case.py` | 21 | The core orchestration: fixed check order (auth→allowlist→rate-limit→budget→route→cache→provider), retry/failover decision-making, cache hit/miss paths, `auto` resolution — against fakes for every dependency |
| `test_gateway_config.py` | 11 | Provider-for-model resolution, alias/fallback-chain parsing, config cross-validation |
| `test_seed_data.py` | 10 | JSON loaders fail loudly and specifically on malformed config, never silently |
| `test_cache_similarity.py` | 10 | Pure `cosine_similarity` math — no embedding model, just vectors |
| `test_redis_adapters.py` | 10 | Rate limiter / budget adapter logic against a scriptable fake Redis client |
| `test_routing_service.py` | 8 | k-NN classification logic, tie-avoidance, `k` clamping |
| `test_streaming.py` | 8 | SSE chunk forwarding, mid-stream failure → terminal error event with no `[DONE]`, client-disconnect cleanup |
| `test_circuit_breaker.py` | 7 | Open/closed/half-open state transitions in isolation |
| `test_cost.py` | 6 | Cost computation from usage × price table |
| `test_cache_decision_service.py` | 5 | Best-match selection given a list of candidates + a threshold |
| `test_accounting_repository.py` | 2 | SQL statement shape for the atomic spend increment (against a fake session) |

**What a unit test in this codebase is *not* allowed to depend on**: a running process other than
the test runner itself. If a test needs Postgres, Redis, or a real HTTP call, it does not belong
here — it belongs in Layer 2 or 3.

## Layer 2: Integration Tests

`tests/integration/` — 34 tests, real FastAPI app + `TestClient`, fakes behind every port, no
Docker, run in a few seconds.

| File | Tests | What it proves |
|---|---|---|
| `test_chat_completions_api.py` | 20 | The full `POST /v1/chat/completions` HTTP contract: header presence, streaming, auth rejection shapes, allowlist rejection, cache hit/miss/disabled, unknown-model handling |
| `test_admin_api.py` | 6 | Admin auth (session cookie *and* raw bearer token, both accepted), usage/logs/cache-stats response shapes, per-key filtering |
| `test_auth_and_dashboard.py` | 8 | Self-service registration → immediate key usability, duplicate-email rejection, login/logout, **cross-account dashboard isolation**, key create/rotate/disable |

The point of this layer: prove the *wiring* is correct — the right dependency gets resolved, the
right middleware runs, the right exception maps to the right status code — without needing the
slower, harder-to-reproduce real infrastructure underneath it. A bug where `get_accounting_repo`
was accidentally wired to the wrong `app.state` attribute would be caught here, at the seam, not
requiring a live Postgres to notice.

## Layer 3: Opt-In Real-Infrastructure Tests

`tests/integration_infra/` — 14 tests, real Postgres, real Redis, and (for 3 of them) the real
`sentence-transformers` embedding model. Excluded from the default `pytest` run
(`addopts = "-m 'not integration_infra'"` in `pyproject.toml`) and run explicitly:

```bash
docker compose up -d postgres redis
uv run pytest -m integration_infra
```

**This layer exists because some properties are, by construction, impossible to prove against a
fake.** A `FakeAccountingPort` has no real race condition to lose an update to — it's single-threaded
Python manipulating a dict. Only a real database, hit by real concurrent connections, can prove a
concurrent-write race doesn't exist.

| File | Tests | What only real infra can prove |
|---|---|---|
| `test_usage_accounting_concurrency.py` | 2 | **The single most grading-relevant test in the repo** (`PRISM_PROBLEM_STATEMENT.md` §Assessment Criteria: "gateway correctness under pressure — 25%"). Fires real concurrent writes at Postgres and asserts the total is exactly the sum — no lost updates. See results below. |
| `test_account_repository_live.py` | 4 | The `accounts.email` unique constraint is real (a fake dict can't enforce a SQL constraint); key-ownership scoping and rotate/disable against real foreign-keyed rows |
| `test_semantic_cache_real_embeddings.py` | 3 | The actual graded claim — `req_cache_a1`/`a2` hit, `a3` doesn't — against the *real* embedding model's real vector math, not a hand-picked fake vector |
| `test_redis_adapters_live.py` | 4 | The real `redis.asyncio` client's actual exception types are what the adapters' `except` clauses expect (a fake can be wrong about what a real library raises) |
| `test_circuit_breaker_recovery.py` | 1 | The breaker's *full* outage-and-recovery cycle against a real Redis it stops and restarts via `docker compose` — requires the Docker CLI and host networking, so this one specifically only runs from a host shell, not from inside a container |

### Real Concurrency Results

```
test_concurrent_record_success_has_no_lost_updates: 50 concurrent record_success calls,
  same virtual key, same cost ($0.013) and usage per call
  → total spend == cost × 50, exactly, within float tolerance

test_concurrent_record_success_counts_every_request_and_token: 30 concurrent calls,
  16 marked cache_hit, 14 marked ok
  → usage_records.requests == 30
  → usage_records.prompt_tokens == 3 × 30 == 90
  → usage_records.completion_tokens == 4 × 30 == 120
  → usage_records.cache_hits == 15 (every other call, i % 2 == 0)
  → request_log row count == 30 (exactly one row per call — the ADR-016 atomicity
    claim: the usage increment and the request-log insert either both land or neither does)
```

Zero lost updates across 80 total concurrent writes in this run. This is the direct, empirical proof
behind ADR-002's atomic-increment design (`INSERT ... ON CONFLICT DO UPDATE SET spent_usd =
spent_usd + EXCLUDED.spent_usd`) — a naive `SELECT` then `UPDATE` would lose updates under this
exact load, and this test is specifically shaped to make that failure mode visible if it existed.

### Full Run

```
tests/integration_infra/test_account_repository_live.py::test_duplicate_email_is_rejected PASSED
tests/integration_infra/test_account_repository_live.py::test_key_ownership_is_scoped_per_account PASSED
tests/integration_infra/test_account_repository_live.py::test_rotate_disables_old_key_and_issues_a_new_one PASSED
tests/integration_infra/test_account_repository_live.py::test_disable_key_not_owned_by_account_returns_false PASSED
tests/integration_infra/test_redis_adapters_live.py::test_rate_limiter_admits_exactly_the_limit_then_rejects PASSED
tests/integration_infra/test_redis_adapters_live.py::test_budget_admits_then_rejects_after_real_redis_spend_recorded PASSED
tests/integration_infra/test_redis_adapters_live.py::test_rate_limiter_fails_open_against_unreachable_redis PASSED
tests/integration_infra/test_redis_adapters_live.py::test_budget_fails_closed_against_unreachable_redis PASSED
tests/integration_infra/test_semantic_cache_real_embeddings.py::test_cache_hits_paraphrase_pair_a_and_rejects_the_near_miss PASSED
tests/integration_infra/test_semantic_cache_real_embeddings.py::test_documented_gap_pair_b_does_not_clear_the_pair_a_threshold PASSED
tests/integration_infra/test_semantic_cache_real_embeddings.py::test_candidates_are_scoped_per_key_and_per_alias PASSED
tests/integration_infra/test_usage_accounting_concurrency.py::test_concurrent_record_success_has_no_lost_updates PASSED
tests/integration_infra/test_usage_accounting_concurrency.py::test_concurrent_record_success_counts_every_request_and_token PASSED
tests/integration_infra/test_circuit_breaker_recovery.py::test_rate_limiter_fails_open_during_outage_then_really_enforces_after_recovery PASSED
```

**14/14 passed** (run across two sessions — 13 via a container attached to the Docker network, 1
requiring a host shell with Docker CLI access for its own `docker compose stop`/`start redis` calls;
see the aside below on *why* two sessions were needed).

## Layer 4: Black-Box Verification Scripts

`scripts/smoke_test.py`, `scripts/load_test.py`, `scripts/routing_eval.py` — zero dependencies
(Python stdlib only), talk to a running gateway purely over HTTP, exactly the way a real client
would. These prove the system from *outside* — no access to internals, no fakes, no test-only code
paths.

Full results, with explanations, are in `docs/VERIFICATION_REPORT.md` §1–3. Headline numbers:

| Script | Result |
|---|---|
| Smoke test | 17 passed, 1 documented WARN, 0 failed |
| Load test (10 rpm limit, 30 req @ concurrency 10) | 0 over-admission, cost reconciles exactly |
| Routing eval (20 labeled cases) | **85.0% accuracy**, beating the ~60% length-only baseline |

**Why these are a separate layer from the pytest suites**: pytest tests can accidentally pass because
of shared test-only assumptions (a fixture that's subtly too convenient, a fake that's subtly too
forgiving). A black-box script that only ever sends real HTTP requests and reads real HTTP responses
has no way to cheat — it's testing the same interface a paying customer would hit.

## Performance Benchmark: Throughput, Latency Percentiles, Cache Impact

`scripts/load_test.py` (Layer 4) reports avg/p95 latency, but that's a side effect of its real
purpose — proving zero over-admission under a rate-limit burst, not a clean latency profile. For a
proper percentile breakdown, `scripts/bench_latency.py` is a small supplementary benchmarking tool
(stdlib-only, same style as the other scripts, **not** one of the graded verification scripts) built
specifically to produce this section.

```bash
# Throughput + p50/p90/p95/p99 across concurrency levels, against a cache-disabled,
# high-rate-limit key so every request is a real round trip, not an artificial cache hit
uv run python scripts/bench_latency.py --url http://localhost:8080 \
    --key prism-sk-research-4d5e6f --model fast --concurrency 1 10 25 50 --requests-per-level 60

# Cache hit vs. miss latency, side by side
uv run python scripts/bench_latency.py --url http://localhost:8080 \
    --key prism-sk-search-1a2b3c --model fast --cache-comparison --cache-comparison-n 20
```

### Concurrency Sweep

```
concurrency   ok/total     throughput     min     p50     p90     p95     p99     max  (ms)
-------------------------------------------------------------------------------------------
          1    60/60          20.5 rps      15      31      62      78      94     735
         10    60/60          46.8 rps      93     141     500     531     593     625
         25    60/60          43.1 rps     125     422     969    1078    1171    1219
         50    60/60          44.6 rps     266    1063    1204    1234    1266    1266
```

**Zero errors at every concurrency level** — 240/240 requests succeeded. Throughput roughly doubles
from concurrency 1 to 10 (~20 → ~47 rps), then flattens — p95 latency keeps climbing (78ms → 1234ms)
while throughput stops improving, the classic signature of a saturated resource somewhere in the
path pushing requests into a queue rather than processing them faster.

**Read this honestly, not as a raw server number**: this measures the *whole* round trip — Python's
`urllib` opening a fresh, non-keep-alive TCP connection per request, through Docker Desktop's network
virtualization on this machine, into the gateway, out to the mock provider, and back — using the same
one-thread-per-request, no-connection-pooling client pattern `load_test.py` itself uses (deliberately
kept consistent with the provided scripts' style). At concurrency 50, that's 50 Python threads each
blocked on their own fresh connection setup, which is very likely where the plateau actually comes
from, not necessarily the gateway's own request handling. A proper isolated server-side p99 would
need a persistent-connection load generator (`k6`, `locust`, `wrk`) and ideally bypass this
single-machine's Docker Desktop networking layer entirely — named here as a concrete, scoped next
step rather than overclaiming what a stdlib script measures.

### Cache Hit vs. Miss Latency

```
                   p50     p90     p95     p99    mean  (ms)
------------------------------------------------------------
    cache MISS     375     719     719     719     456
     cache HIT     344     391     406     422     349

Mean latency reduction from a cache hit: 23.5%
```

20 genuinely distinct prompts (different topics, not one template with a random tag prepended — see
the code comment in `bench_latency.py` for why that distinction matters, the same lesson from the
load test's token-reconciliation finding above), fired once cold (all misses, confirmed 0 hits) and
once warm (all hits, confirmed 20/20 hits).

**A real reduction, but a modest-looking percentage for a specific, honest reason**: the mock
providers respond in tens of milliseconds, so there isn't much upstream latency for a cache hit to
skip past — a hit still pays for auth, allowlist, rate-limit, budget, and the embedding + Postgres
candidate-fetch it takes to *find* the match. Against a real provider with typical 500ms–2s response
times, the same $0-cost, no-upstream-call hit would represent a dramatically larger relative latency
win — the *cost* savings (100% of tokens, proven exactly in the verification report) is the number
that doesn't depend on which provider is behind it; the *latency* savings scales with how slow the
provider being skipped actually is.

### For a Resume / Interview

Fair, defensible phrasings this benchmark actually supports:

- "Load-tested a self-built LLM gateway to 50 concurrent connections with zero errors; measured
  p50/p90/p95/p99 latency and throughput across concurrency levels using a custom benchmarking
  harness."
- "Proved semantic caching reduced mean response latency by 23.5% against mock providers (and
  eliminated 100% of token cost on a hit) via a controlled hit-vs-miss latency comparison."
- "Proved zero lost updates across 50 concurrent writes to a shared budget counter against a real
  Postgres instance" (this one from the concurrency-proof section above, arguably the strongest
  single line for a systems-focused interview, since it's the property most directly tied to
  correctness rather than just speed).

## Layer 5: Manual Failure Drill

Four live fault-injection scenarios against the mock providers' own admin endpoint
(`POST /admin/config`), each confirmed via response headers *and* the resulting persisted
`request_log` row *and* `/metrics` counters — three independent signals agreeing, not just one.

Full results: `docs/VERIFICATION_REPORT.md` §4. This layer exists because retry/failover logic is
exactly the kind of code that looks correct in a unit test (where you control every failure
precisely) but has surprises under a real timing-dependent fault — an actual dropped connection, an
actual slow response, an actual flaky provider recovering mid-request.

## A Real Bug Found and Fixed While Producing This Report

Worth documenting on its own, since finding this *is* the kind of thing worth being able to describe
in an interview: while running the opt-in suite for this report, `pytest -m integration_infra` threw
a hard `ScopeMismatch` error on 3 tests in `test_semantic_cache_real_embeddings.py`:

```
ScopeMismatch: You tried to access the function scoped fixture settings with a module
scoped request object. Requesting fixture stack:
  test_semantic_cache_real_embeddings.py:28:  def embedder(settings)
Requested fixture:
  conftest.py:32:  def settings()
```

**Root cause**: `embedder` is deliberately `scope="module"` — load the real (slow-ish)
`sentence-transformers` model once per test module, not once per test. But it requested `settings`,
which had pytest's *default* scope (function). A fixture can only depend on a fixture at least as
broad as itself — a module-scoped fixture can't safely hold a reference to something that gets torn
down after every single test. This is a real, pre-existing latent bug: `pyproject.toml` pins
`pytest>=8.3` with no upper bound, so `uv.lock` resolved to `pytest==9.1.1`, and pytest 9 promoted
this from a warning to a hard error. Under whatever pytest 8.x version this project would have
resolved to at write-time, it likely only warned.

**Fix**: `tests/integration_infra/conftest.py`'s `settings` fixture is now `scope="session"` — safe,
since it's a pure env-var read with zero per-test mutation anywhere in the suite (confirmed by
grepping for `monkeypatch`/`setenv`/`os.environ` across the directory before making the change, not
assumed). One-line fix, verified by rerunning the full suite clean afterward, and the default suite
+ `ruff check` rerun to confirm nothing else was affected.

**The lesson**: a test suite that's never been run against its own freshly-resolved dependency
versions can silently carry a latent bug for a long time — `--locked` pins *which* versions get
installed, but doesn't retroactively catch a stricter rule a newer version starts enforcing until you
actually run it. This is exactly why the opt-in suite existing and occasionally actually being run
(not just written and forgotten) matters.

### Aside: a local-machine environment gotcha, and why numbers came from two sessions

Running the suite from a plain host shell initially failed on Postgres auth
(`InvalidPasswordError`) for every Postgres-touching test, despite `docker exec ... psql` working
fine *inside* the container. Root cause: a stray, unrelated native `postgres.exe` process was
already bound to port 5432 on the host, silently intercepting `localhost:5432` traffic before it
ever reached Docker's published port — Docker's own container-to-container networking was never
affected, only host-to-container. Confirmed with `Get-NetTCPConnection -LocalPort 5432` and
`Get-Process`. Fixed by stopping that process; when it turned out to need elevated permissions this
shell didn't have, the 13 Postgres-dependent tests were instead run from inside a throwaway
container attached to the same Docker network (`postgres`/`redis` hostnames resolve there without
touching the host port at all) — which is also, incidentally, a legitimate pattern worth knowing:
container-to-container networking sidesteps host-level port conflicts entirely. The one test that
*must* run from a real host shell (`test_circuit_breaker_recovery.py`, because it shells out to
`docker compose stop`/`start` itself) had already passed cleanly in the very first host attempt,
before the Postgres port issue was even discovered — so all 14 tests have real, confirmed passes,
just gathered across two runs instead of one.

## Full Metrics Summary

| Metric | Value |
|---|---|
| Default test suite (no Docker) | **133 passed**, 0 failed, ~20s runtime |
| Opt-in real-infra suite | **14/14 passed** (across two sessions — see aside above) |
| Total automated tests | **147** |
| `ruff check src tests` | clean |
| Smoke test | **17 passed / 1 documented WARN / 0 failed** |
| Load test over-admission | **0** (10 accepted, limit 10) |
| Load test cost reconciliation | **exact** (client sum == ledger, within float rounding) |
| Routing eval accuracy | **85.0%** (17/20), vs. ~60% length-only baseline |
| Concurrency proof (record_success) | **50 concurrent writes → 0 lost updates**; **30 concurrent writes → exact request/token/cache-hit counts, 1:1 request_log rows** |
| Semantic cache — graded pair (a1/a2/a3) | hit / hit / miss — exactly as required |
| Semantic cache — documented gap (b1/b2) | miss (ADR-023, empirically investigated across 8 approaches) |
| Manual failure drill | 4/4 scenarios confirmed via headers + request_log + `/metrics` |
| Gateway added latency (coarse, server-side) | ~5–11ms against near-instant mock providers |
| Client-observed p50/p95/p99 @ concurrency 50 | 1063ms / 1234ms / 1266ms (full round trip; see caveat below) |
| Peak measured throughput | ~47 req/s @ concurrency 10, 0 errors at any concurrency level tested |
| Cache hit mean latency reduction | 23.5% (mock providers; larger in absolute terms against a real, slower provider) |
| Real bugs found and fixed during this pass | 1 (pytest 9 fixture-scope enforcement) |
