"""Shared in-memory fakes for every application-layer port, used by both the
unit suite (tests/unit/test_chat_completion_use_case.py) and the integration
suite (tests/integration/conftest.py) — the same fakes so a rejection path
tested at the use-case level and the same path tested through the real
FastAPI app agree on what "rejected" looks like.
"""

from __future__ import annotations

from prism.application.ports import ProviderCompletion, ProviderStreamChunk
from prism.application.routing_service import RoutingDecision


class FakeProviderPort:
    """`response`/`error` cover the original single-outcome Milestone 1/2
    tests. `responses` and `stream_outcomes` are Milestone 3's scripted mode
    for exercising `ChatCompletionUseCase`'s retry/failover chain: each is a
    list consumed one entry per call (the last entry repeats if a test's code
    path calls more times than scripted, so an unexpectedly-long retry loop
    fails loudly on an assertion rather than an IndexError).

    `stream_outcomes` entries are themselves lists mixing
    `ProviderStreamChunk`s and `Exception` instances, consumed in order by
    `stream_complete`: an `Exception` encountered before any chunk simulates
    a pre-commit failure (retryable per its own `retryable` attribute); one
    after some chunks simulates a mid-stream failure.
    """

    def __init__(
        self,
        response: ProviderCompletion | None = None,
        error: Exception | None = None,
        responses: list[ProviderCompletion | Exception] | None = None,
        stream_outcomes: list[list[ProviderStreamChunk | Exception]] | None = None,
    ):
        self._response = response
        self._error = error
        self._responses = responses
        self._stream_outcomes = stream_outcomes
        self._call_index = 0
        self._stream_call_index = 0
        self.calls: list[dict] = []
        self.stream_calls: list[dict] = []

    async def complete(self, *, provider, model, messages):
        self.calls.append({"provider": provider, "model": model, "messages": messages})
        if self._responses is not None:
            index = min(self._call_index, len(self._responses) - 1)
            self._call_index += 1
            outcome = self._responses[index]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        if self._error:
            raise self._error
        return self._response

    async def stream_complete(self, *, provider, model, messages):
        self.stream_calls.append({"provider": provider, "model": model, "messages": messages})
        if self._stream_outcomes is None:
            return
        index = min(self._stream_call_index, len(self._stream_outcomes) - 1)
        self._stream_call_index += 1
        for item in self._stream_outcomes[index]:
            if isinstance(item, Exception):
                raise item
            yield item


class FakeRateLimiterPort:
    def __init__(self, admit: bool = True):
        self._admit = admit
        self.calls: list = []

    async def admit(self, virtual_key) -> bool:
        self.calls.append(virtual_key)
        return self._admit


class FakeBudgetPort:
    def __init__(self, has_budget: bool = True):
        self._has_budget = has_budget
        self.check_calls: list = []
        self.record_calls: list[tuple] = []

    async def has_budget_remaining(self, virtual_key) -> bool:
        self.check_calls.append(virtual_key)
        return self._has_budget

    async def record_spend(self, virtual_key, cost) -> None:
        self.record_calls.append((virtual_key, cost))


class FakeAccountingPort:
    """Matches the real `AccountingPort` contract: `record_success` and
    `record_upstream_error` never raise (see docs/decisions.md ADR-016) — if
    a test wants to prove the use case behaves correctly when Postgres is
    unreachable, that belongs against `PostgresAccountingRepository` itself
    (tests/unit/test_accounting_repository.py), not this fake, since the
    real safety net lives in the infrastructure adapter, not the use case."""

    def __init__(self):
        self.success_calls: list[tuple] = []
        self.upstream_error_calls: list = []

    async def record_success(self, virtual_key, cost, usage, entry, *, cache_hit) -> None:
        self.success_calls.append((virtual_key, cost, usage, entry, cache_hit))

    async def record_upstream_error(self, entry) -> None:
        self.upstream_error_calls.append(entry)

    async def get_current_spend(self, virtual_key: str, period: str) -> float:
        return 0.0


class FakeEmbeddingPort:
    """Returns a fixed, configurable vector regardless of input text — tests
    that care about *which* vector was produced pass one in; tests that only
    care that embedding happened (or didn't) read `.calls`. `error`, if set,
    is raised instead — for exercising the cache lookup's failure-tolerance
    (docs/decisions.md ADR-024)."""

    def __init__(self, vector: tuple[float, ...] = (1.0, 0.0, 0.0), error: Exception | None = None):
        self._vector = vector
        self._error = error
        self.calls: list[str] = []

    async def embed(self, text: str) -> tuple[float, ...]:
        self.calls.append(text)
        if self._error:
            raise self._error
        return self._vector


class FakeCachePort:
    """In-memory `CachePort`: `candidates` filters a fixed seed list by
    `(virtual_key, alias)` exactly like the real Postgres query scopes its
    `WHERE` clause — tests that want to prove per-key/per-alias scoping can
    seed candidates for a *different* key/alias and assert they never come
    back. `candidates_error`, if set, is raised instead — for exercising the
    cache lookup's failure-tolerance (docs/decisions.md ADR-024)."""

    def __init__(self, candidates: list | None = None, candidates_error: Exception | None = None):
        self._candidates = list(candidates) if candidates else []
        self._candidates_error = candidates_error
        self.stored: list[dict] = []
        self.hits: list[int] = []

    async def candidates(self, *, virtual_key: str, alias: str) -> list:
        if self._candidates_error:
            raise self._candidates_error
        return [
            c for c in self._candidates if c.virtual_key == virtual_key and c.alias == alias
        ]

    async def store(self, *, virtual_key, alias, prompt_text, embedding, response_body) -> None:
        self.stored.append(
            {
                "virtual_key": virtual_key,
                "alias": alias,
                "prompt_text": prompt_text,
                "embedding": embedding,
                "response_body": response_body,
            }
        )

    async def record_hit(self, entry_id) -> None:
        self.hits.append(entry_id)


class FakeRoutingService:
    """Classifies every prompt to the same fixed `(alias, reason)` —
    `ChatCompletionUseCase` never constructs a `RoutingService` itself, so
    tests that don't exercise `auto` can pass this in without needing real
    labeled examples or a real embedding model."""

    def __init__(self, alias: str = "fast", reason: str = "auto: fake classification"):
        self._alias = alias
        self._reason = reason
        self.calls: list[str] = []

    async def classify(self, prompt: str) -> RoutingDecision:
        self.calls.append(prompt)
        return RoutingDecision(alias=self._alias, reason=self._reason)
