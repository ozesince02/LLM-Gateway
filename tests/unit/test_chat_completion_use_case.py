"""Exercises ChatCompletionUseCase end-to-end against fakes for every port —
no HTTP server, no Redis, no Postgres, no network. This is the concrete
payoff of the ADR-007 layering: the whole allowlist/rate-limit/budget/
routing/accounting decision chain is verified without any live
infrastructure (PRISM_PROBLEM_STATEMENT.md §Technical Requirements: "Keep
the provider integration behind an adapter so it can be pointed at mocks in
tests" — extended here to every port, not just the provider).
"""

from __future__ import annotations

import pytest

from prism.application.chat_completion import ChatCompletionRequest, ChatCompletionUseCase
from prism.application.ports import ProviderCompletion
from prism.domain.entities import (
    ModelAlias,
    ModelPrice,
    Provider,
    RateLimit,
    SemanticCacheConfig,
    VirtualKey,
)
from prism.domain.errors import (
    BudgetExceededError,
    ModelNotAllowedError,
    RateLimitExceededError,
    UnknownModelError,
    UpstreamError,
)
from prism.domain.gateway_config import GatewayConfig
from prism.domain.value_objects import Usage
from tests.fakes import (
    FakeBudgetPort,
    FakeProviderPort,
    FakeRateLimiterPort,
    FakeRequestLogPort,
    FakeUsageRepositoryPort,
)


def _gateway_config() -> GatewayConfig:
    return GatewayConfig(
        providers={
            "alpha": Provider(name="alpha", base_url="http://alpha/v1", api_key="k1"),
            "beta": Provider(name="beta", base_url="http://beta/v1", api_key="k2"),
        },
        model_aliases={
            "fast": ModelAlias(alias="fast", primary="alpha-small", fallbacks=("beta-small",)),
            "smart": ModelAlias(alias="smart", primary="alpha-large", fallbacks=("beta-large",)),
        },
        model_prices={
            "alpha-small": ModelPrice(model="alpha-small", input_per_1m=0.15, output_per_1m=0.60),
            "alpha-large": ModelPrice(model="alpha-large", input_per_1m=3.00, output_per_1m=15.00),
        },
    )


def _virtual_key(**overrides) -> VirtualKey:
    defaults = dict(
        virtual_key="test-key",
        team="test-team",
        monthly_budget_usd=50.0,
        rate_limit=RateLimit(requests_per_minute=60),
        model_allowlist=("fast", "smart"),
        semantic_cache=SemanticCacheConfig(enabled=False),
    )
    defaults.update(overrides)
    return VirtualKey(**defaults)


def _use_case(
    provider: FakeProviderPort | None = None,
    rate_limiter: FakeRateLimiterPort | None = None,
    budget: FakeBudgetPort | None = None,
    usage_repository: FakeUsageRepositoryPort | None = None,
    request_log: FakeRequestLogPort | None = None,
) -> tuple[ChatCompletionUseCase, dict]:
    fakes = {
        "provider": provider or FakeProviderPort(),
        "rate_limiter": rate_limiter or FakeRateLimiterPort(),
        "budget": budget or FakeBudgetPort(),
        "usage_repository": usage_repository or FakeUsageRepositoryPort(),
        "request_log": request_log or FakeRequestLogPort(),
    }
    use_case = ChatCompletionUseCase(
        _gateway_config(),
        fakes["provider"],
        fakes["rate_limiter"],
        fakes["budget"],
        fakes["usage_repository"],
        fakes["request_log"],
    )
    return use_case, fakes


async def test_execute_resolves_alias_and_calls_correct_provider():
    completion = ProviderCompletion(
        raw_body={"id": "chatcmpl-1", "choices": [], "usage": {}},
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    use_case, fakes = _use_case(provider=FakeProviderPort(response=completion))

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _virtual_key(),
    )

    assert fakes["provider"].calls[0]["provider"].name == "alpha"
    assert fakes["provider"].calls[0]["model"] == "alpha-small"
    assert result.route.header_value == "alpha/alpha-small"
    assert result.route.is_fallback is False
    assert result.cache_status == "miss"
    assert result.body is completion.raw_body


async def test_execute_computes_cost_from_provider_usage():
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=1_000_000, completion_tokens=500_000, total_tokens=1_500_000),
    )
    use_case, _ = _use_case(provider=FakeProviderPort(response=completion))

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _virtual_key(),
    )

    assert result.cost.usd == pytest.approx(0.15 + 0.30)


async def test_execute_unknown_alias_raises_before_calling_provider():
    use_case, fakes = _use_case()
    # Allowlist includes the literal (nonexistent) alias string, so this
    # isolates resolve_alias's own failure from the allowlist check that now
    # runs before it.
    virtual_key = _virtual_key(model_allowlist=("no-such-alias",))

    with pytest.raises(UnknownModelError):
        await use_case.execute(
            ChatCompletionRequest(
                model="no-such-alias", messages=[{"role": "user", "content": "hi"}]
            ),
            virtual_key,
        )
    assert fakes["provider"].calls == []


async def test_execute_propagates_upstream_error_and_logs_it():
    use_case, fakes = _use_case(
        provider=FakeProviderPort(error=UpstreamError("alpha", "boom"))
    )

    with pytest.raises(UpstreamError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            _virtual_key(),
        )

    # Reached the provider, so it's a completed transaction (ADR-013), not a
    # rejection — it gets a request_log row, with zero cost since no usage
    # was ever returned.
    assert len(fakes["request_log"].entries) == 1
    entry = fakes["request_log"].entries[0]
    assert entry.status == "upstream_error"
    assert entry.cost_usd == 0.0
    assert fakes["usage_repository"].record_calls == []


async def test_execute_model_not_allowed_raises_before_any_io():
    use_case, fakes = _use_case()
    virtual_key = _virtual_key(model_allowlist=("smart",))  # "fast" not allowed

    with pytest.raises(ModelNotAllowedError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            virtual_key,
        )

    assert fakes["provider"].calls == []
    assert fakes["rate_limiter"].calls == []
    assert fakes["budget"].check_calls == []


async def test_execute_rate_limit_exceeded_raises_before_budget_or_provider():
    use_case, fakes = _use_case(rate_limiter=FakeRateLimiterPort(admit=False))

    with pytest.raises(RateLimitExceededError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            _virtual_key(),
        )

    assert fakes["provider"].calls == []
    assert fakes["budget"].check_calls == []


async def test_execute_budget_exceeded_raises_before_provider():
    use_case, fakes = _use_case(budget=FakeBudgetPort(has_budget=False))

    with pytest.raises(BudgetExceededError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            _virtual_key(),
        )

    # Rate limiter (checked before budget) did run; the provider never did.
    assert fakes["rate_limiter"].calls != []
    assert fakes["provider"].calls == []


@pytest.mark.parametrize(
    "build_use_case",
    [
        lambda: _use_case(rate_limiter=FakeRateLimiterPort(admit=False)),
        lambda: _use_case(budget=FakeBudgetPort(has_budget=False)),
    ],
)
async def test_execute_rejections_never_write_a_request_log_row(build_use_case):
    """The concrete regression test for ADR-013: a rejection must never
    reach RequestLogPort.record — that's the whole DDoS-amplification
    argument, enforced by control flow (the raise happens before the call),
    not by remembering not to call it."""
    use_case, fakes = build_use_case()

    with pytest.raises((RateLimitExceededError, BudgetExceededError)):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            _virtual_key(),
        )

    assert fakes["request_log"].entries == []


async def test_execute_model_not_allowed_never_writes_a_request_log_row():
    use_case, fakes = _use_case()
    virtual_key = _virtual_key(model_allowlist=())

    with pytest.raises(ModelNotAllowedError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            virtual_key,
        )

    assert fakes["request_log"].entries == []


async def test_execute_success_records_usage_and_request_log():
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    use_case, fakes = _use_case(provider=FakeProviderPort(response=completion))
    virtual_key = _virtual_key()

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        virtual_key,
    )

    assert len(fakes["usage_repository"].record_calls) == 1
    recorded_key, recorded_cost, recorded_usage, cache_hit = fakes[
        "usage_repository"
    ].record_calls[0]
    assert recorded_key is virtual_key
    assert recorded_cost.usd == result.cost.usd
    assert recorded_usage == completion.usage
    assert cache_hit is False

    assert len(fakes["budget"].record_calls) == 1
    assert fakes["budget"].record_calls[0][1].usd == result.cost.usd

    assert len(fakes["request_log"].entries) == 1
    entry = fakes["request_log"].entries[0]
    assert entry.status == "ok"
    assert entry.virtual_key == virtual_key.virtual_key
    assert entry.cost_usd == result.cost.usd
    assert entry.resolved_provider == "alpha"
    assert entry.resolved_model == "alpha-small"
