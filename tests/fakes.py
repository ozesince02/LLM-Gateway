"""Shared in-memory fakes for every application-layer port, used by both the
unit suite (tests/unit/test_chat_completion_use_case.py) and the integration
suite (tests/integration/conftest.py) — the same fakes so a rejection path
tested at the use-case level and the same path tested through the real
FastAPI app agree on what "rejected" looks like.
"""

from __future__ import annotations

from dataclasses import replace

from prism.application.ports import ProviderCompletion, ProviderStreamChunk
from prism.application.routing_service import RoutingDecision
from prism.domain.entities import Account, CacheStats, VirtualKey
from prism.domain.errors import DuplicateEmailError
from prism.infrastructure.db.account_repository import generate_virtual_key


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

    # ---- Admin/dashboard reporting (docs/decisions.md ADR-025) ----
    # Not part of the real `AccountingPort` protocol; added here purely so
    # tests can seed a fake usage/logs picture without real Postgres.

    def seed_usage(self, *usage_summaries) -> None:
        self._usage_summaries = list(usage_summaries)

    def seed_logs(self, *entries) -> None:
        self._request_logs = list(entries)

    async def usage_summary(self, *, virtual_keys, period_from, period_to):
        summaries = getattr(self, "_usage_summaries", [])
        if virtual_keys is None:
            return list(summaries)
        by_key = {s.virtual_key: s for s in summaries}
        return [by_key[k] for k in virtual_keys if k in by_key]

    async def list_request_logs(self, *, virtual_keys, limit):
        logs = getattr(self, "_request_logs", [])
        if virtual_keys is not None:
            logs = [entry for entry in logs if entry.virtual_key in virtual_keys]
        return logs[:limit]

    async def cache_stats(self, *, virtual_keys):
        logs = getattr(self, "_request_logs", [])
        if virtual_keys is not None:
            logs = [entry for entry in logs if entry.virtual_key in virtual_keys]
        hits = sum(1 for entry in logs if entry.cache == "hit")
        misses = sum(1 for entry in logs if entry.cache == "miss")
        label = virtual_keys[0] if virtual_keys is not None and len(virtual_keys) == 1 else None
        return CacheStats(virtual_key=label, hits=hits, misses=misses)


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


class FakeAccountRepository:
    """In-memory `AccountRepository` (docs/decisions.md ADR-026) — same
    ownership/duplicate-email/rotate-disable semantics as
    `PostgresAccountRepository`, no real Postgres required for router-level
    tests."""

    def __init__(self):
        self._accounts_by_email: dict[str, Account] = {}
        self._accounts_by_id: dict[int, Account] = {}
        self._next_id = 1
        self._keys: dict[str, VirtualKey] = {}

    async def create_account(self, *, email: str, password_hash: str) -> Account:
        if email in self._accounts_by_email:
            raise DuplicateEmailError(email)
        account = Account(id=self._next_id, email=email, password_hash=password_hash)
        self._next_id += 1
        self._accounts_by_email[email] = account
        self._accounts_by_id[account.id] = account
        return account

    async def get_account_by_email(self, email: str) -> Account | None:
        return self._accounts_by_email.get(email)

    async def get_account_by_id(self, account_id: int) -> Account | None:
        return self._accounts_by_id.get(account_id)

    async def create_virtual_key_for_account(
        self, *, account_id: int, key: VirtualKey
    ) -> VirtualKey:
        self._keys[key.virtual_key] = key
        return key

    async def list_keys_for_account(self, account_id: int) -> list[VirtualKey]:
        return [k for k in self._keys.values() if k.account_id == account_id]

    async def get_owned_key(self, *, account_id: int, virtual_key: str) -> VirtualKey | None:
        key = self._keys.get(virtual_key)
        return key if key is not None and key.account_id == account_id else None

    async def disable_key(self, *, account_id: int, virtual_key: str) -> bool:
        key = await self.get_owned_key(account_id=account_id, virtual_key=virtual_key)
        if key is None:
            return False
        self._keys[virtual_key] = replace(key, status="disabled")
        return True

    async def rotate_key(self, *, account_id: int, virtual_key: str) -> VirtualKey | None:
        old = await self.get_owned_key(account_id=account_id, virtual_key=virtual_key)
        if old is None:
            return None
        await self.disable_key(account_id=account_id, virtual_key=virtual_key)
        new_key = VirtualKey(
            virtual_key=generate_virtual_key(old.team),
            team=old.team,
            monthly_budget_usd=old.monthly_budget_usd,
            rate_limit=old.rate_limit,
            model_allowlist=old.model_allowlist,
            semantic_cache=old.semantic_cache,
            account_id=account_id,
        )
        return await self.create_virtual_key_for_account(account_id=account_id, key=new_key)

    async def list_all_self_service_keys(self) -> list[VirtualKey]:
        return list(self._keys.values())
