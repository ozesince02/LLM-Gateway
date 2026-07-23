"""Shared in-memory fakes for every application-layer port, used by both the
unit suite (tests/unit/test_chat_completion_use_case.py) and the integration
suite (tests/integration/conftest.py) — the same fakes so a rejection path
tested at the use-case level and the same path tested through the real
FastAPI app agree on what "rejected" looks like.
"""

from __future__ import annotations

from prism.application.ports import ProviderCompletion


class FakeProviderPort:
    def __init__(self, response: ProviderCompletion | None = None, error: Exception | None = None):
        self._response = response
        self._error = error
        self.calls: list[dict] = []

    async def complete(self, *, provider, model, messages):
        self.calls.append({"provider": provider, "model": model, "messages": messages})
        if self._error:
            raise self._error
        return self._response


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
