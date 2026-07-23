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


class FakeUsageRepositoryPort:
    def __init__(self):
        self.record_calls: list[tuple] = []

    async def record_spend(self, virtual_key, cost, usage, *, cache_hit) -> None:
        self.record_calls.append((virtual_key, cost, usage, cache_hit))

    async def get_current_spend(self, virtual_key: str, period: str) -> float:
        return 0.0


class FakeRequestLogPort:
    def __init__(self):
        self.entries: list = []

    async def record(self, entry) -> None:
        self.entries.append(entry)
