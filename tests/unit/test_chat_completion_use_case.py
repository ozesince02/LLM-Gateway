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

from prism.application.cache_decision import CacheDecisionService
from prism.application.chat_completion import ChatCompletionRequest, ChatCompletionUseCase
from prism.application.ports import ProviderCompletion
from prism.domain.entities import (
    CacheEntry,
    ModelAlias,
    ModelPrice,
    Provider,
    RateLimit,
    RetryPolicy,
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
    FakeAccountingPort,
    FakeBudgetPort,
    FakeCachePort,
    FakeEmbeddingPort,
    FakeProviderPort,
    FakeRateLimiterPort,
    FakeRoutingService,
)

# Zero backoff so retry tests don't spend real wall-clock time — attempt
# counts/ordering are what's under test here, not the actual sleep duration
# (that's covered by RetryPolicy.backoff_seconds's own unit test).
_FAST_RETRY_POLICY = RetryPolicy(max_attempts=3, initial_backoff_ms=0, backoff_multiplier=1)


def _gateway_config(retry_policy: RetryPolicy = _FAST_RETRY_POLICY) -> GatewayConfig:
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
            "beta-small": ModelPrice(model="beta-small", input_per_1m=0.10, output_per_1m=0.40),
            "beta-large": ModelPrice(model="beta-large", input_per_1m=2.50, output_per_1m=10.00),
        },
        retry_policy=retry_policy,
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
    accounting: FakeAccountingPort | None = None,
    gateway_config: GatewayConfig | None = None,
    embedding: FakeEmbeddingPort | None = None,
    cache: FakeCachePort | None = None,
    routing: FakeRoutingService | None = None,
) -> tuple[ChatCompletionUseCase, dict]:
    fakes = {
        "provider": provider or FakeProviderPort(),
        "rate_limiter": rate_limiter or FakeRateLimiterPort(),
        "budget": budget or FakeBudgetPort(),
        "accounting": accounting or FakeAccountingPort(),
        "embedding": embedding or FakeEmbeddingPort(),
        "cache": cache or FakeCachePort(),
        "routing": routing or FakeRoutingService(),
    }
    use_case = ChatCompletionUseCase(
        gateway_config or _gateway_config(),
        fakes["provider"],
        fakes["rate_limiter"],
        fakes["budget"],
        fakes["accounting"],
        fakes["embedding"],
        fakes["cache"],
        CacheDecisionService(),
        fakes["routing"],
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
    use_case, fakes = _use_case(provider=FakeProviderPort(error=UpstreamError("alpha", "boom")))

    with pytest.raises(UpstreamError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            _virtual_key(),
        )

    # Reached the provider, so it's a completed transaction (ADR-013), not a
    # rejection — it gets a request_log row, with zero cost since no usage
    # was ever returned.
    assert len(fakes["accounting"].upstream_error_calls) == 1
    entry = fakes["accounting"].upstream_error_calls[0]
    assert entry.status == "upstream_error"
    assert entry.cost_usd == 0.0
    assert fakes["accounting"].success_calls == []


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
    reach AccountingPort — that's the whole DDoS-amplification argument,
    enforced by control flow (the raise happens before the call), not by
    remembering not to call it."""
    use_case, fakes = build_use_case()

    with pytest.raises((RateLimitExceededError, BudgetExceededError)):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            _virtual_key(),
        )

    assert fakes["accounting"].success_calls == []
    assert fakes["accounting"].upstream_error_calls == []


async def test_execute_model_not_allowed_never_writes_a_request_log_row():
    use_case, fakes = _use_case()
    virtual_key = _virtual_key(model_allowlist=())

    with pytest.raises(ModelNotAllowedError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            virtual_key,
        )

    assert fakes["accounting"].success_calls == []


async def test_execute_success_records_usage_and_request_log_atomically():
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

    # One call carries both the usage aggregate and the log entry together
    # (docs/decisions.md ADR-016) — not two separate calls that could land
    # independently.
    assert len(fakes["accounting"].success_calls) == 1
    recorded_key, recorded_cost, recorded_usage, entry, cache_hit = fakes[
        "accounting"
    ].success_calls[0]
    assert recorded_key is virtual_key
    assert recorded_cost.usd == result.cost.usd
    assert recorded_usage == completion.usage
    assert cache_hit is False
    assert entry.status == "ok"
    assert entry.virtual_key == virtual_key.virtual_key
    assert entry.cost_usd == result.cost.usd
    assert entry.resolved_provider == "alpha"
    assert entry.resolved_model == "alpha-small"

    assert len(fakes["budget"].record_calls) == 1
    assert fakes["budget"].record_calls[0][1].usd == result.cost.usd


# --- Milestone 3: retry + failover (docs/decisions.md ADR-018) ---------------


async def test_execute_retries_transient_failure_on_same_provider_then_succeeds():
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    provider = FakeProviderPort(
        responses=[
            UpstreamError("alpha", "transient blip", retryable=True),
            UpstreamError("alpha", "transient blip", retryable=True),
            completion,
        ]
    )
    use_case, fakes = _use_case(provider=provider)

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _virtual_key(),
    )

    # All 3 attempts stayed on alpha — a retryable failure never advances the
    # chain on its own; it retries the same candidate first.
    assert len(fakes["provider"].calls) == 3
    assert all(call["provider"].name == "alpha" for call in fakes["provider"].calls)
    assert result.route.is_fallback is False

    entry = fakes["accounting"].success_calls[0][3]
    assert entry.retries == 2
    assert entry.route_reason == "primary succeeded on attempt 3"


async def test_execute_non_retryable_failure_skips_straight_to_fallback():
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(
        responses=[
            UpstreamError("alpha", "down (injected)", retryable=False),
            completion,
        ]
    )
    use_case, fakes = _use_case(provider=provider)

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _virtual_key(),
    )

    # Exactly one attempt against alpha (no retry budget spent on a
    # non-retryable failure) before advancing straight to beta.
    assert len(fakes["provider"].calls) == 2
    assert fakes["provider"].calls[0]["provider"].name == "alpha"
    assert fakes["provider"].calls[1]["provider"].name == "beta"
    assert result.route.is_fallback is True
    assert result.route.header_value == "beta/beta-small"

    entry = fakes["accounting"].success_calls[0][3]
    assert entry.retries == 1
    assert entry.fallback is True
    assert "failover" in entry.route_reason


async def test_execute_route_reason_accumulates_every_failed_candidate_in_a_longer_chain():
    """With 2+ fallbacks, the persisted route_reason must name every
    abandoned candidate, not just the one immediately before the successful
    one — otherwise a 3-hop failover silently loses the first hop's failure
    from the debugging trail (docs/decisions.md ADR-018)."""
    gateway_config = GatewayConfig(
        providers={
            "alpha": Provider(name="alpha", base_url="http://alpha/v1", api_key="k1"),
            "beta": Provider(name="beta", base_url="http://beta/v1", api_key="k2"),
            "gamma": Provider(name="gamma", base_url="http://gamma/v1", api_key="k3"),
        },
        model_aliases={
            "fast": ModelAlias(
                alias="fast", primary="alpha-small", fallbacks=("beta-small", "gamma-small")
            ),
        },
        model_prices={
            "alpha-small": ModelPrice(model="alpha-small", input_per_1m=0.15, output_per_1m=0.60),
            "beta-small": ModelPrice(model="beta-small", input_per_1m=0.10, output_per_1m=0.40),
            "gamma-small": ModelPrice(model="gamma-small", input_per_1m=0.05, output_per_1m=0.20),
        },
        retry_policy=_FAST_RETRY_POLICY,
    )
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(
        responses=[
            UpstreamError("alpha", "down (injected)", retryable=False),
            UpstreamError("beta", "down (injected)", retryable=False),
            completion,
        ]
    )
    use_case, fakes = _use_case(provider=provider, gateway_config=gateway_config)

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _virtual_key(),
    )

    assert result.route.header_value == "gamma/gamma-small"
    entry = fakes["accounting"].success_calls[0][3]
    assert "alpha/alpha-small" in entry.route_reason
    assert "beta/beta-small" in entry.route_reason


async def test_execute_exhausts_entire_chain_then_raises_and_logs_upstream_error():
    provider = FakeProviderPort(error=UpstreamError("alpha", "boom", retryable=True))
    use_case, fakes = _use_case(provider=provider)

    with pytest.raises(UpstreamError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            _virtual_key(),
        )

    # 3 attempts against alpha-small, then 3 against beta-small (the fast
    # alias's fallback chain), all exhausted before the caller sees a 502.
    assert len(fakes["provider"].calls) == 6
    assert fakes["accounting"].upstream_error_calls[0].retries == 5


# --- Milestone 4: semantic cache + auto routing (docs/decisions.md ADR-020/021/022/024) ---


def _cache_enabled_key(**overrides) -> VirtualKey:
    return _virtual_key(
        semantic_cache=SemanticCacheConfig(enabled=True, similarity_threshold=0.9), **overrides
    )


async def test_execute_cache_hit_skips_the_provider_entirely():
    cached = CacheEntry(
        virtual_key="test-key",
        alias="fast",
        prompt_text="hi",
        embedding=(1.0, 0.0, 0.0),  # matches FakeEmbeddingPort's default vector
        response_body={"id": "cached", "choices": []},
        entry_id=7,
    )
    provider = FakeProviderPort()
    cache = FakeCachePort([cached])
    use_case, fakes = _use_case(provider=provider, cache=cache)

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _cache_enabled_key(),
    )

    assert result.cache_status == "hit"
    assert result.cost.usd == 0.0
    assert result.body == {"id": "cached", "choices": []}
    assert fakes["provider"].calls == []
    assert cache.hits == [7]
    assert fakes["accounting"].success_calls[0][3].status == "cache_hit"


async def test_execute_cache_miss_stores_after_a_successful_completion():
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(response=completion)
    cache = FakeCachePort()  # no seeded candidates -> guaranteed miss
    use_case, fakes = _use_case(provider=provider, cache=cache)

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _cache_enabled_key(),
    )

    assert result.cache_status == "miss"
    assert len(cache.stored) == 1
    assert cache.stored[0]["alias"] == "fast"
    assert cache.stored[0]["prompt_text"] == "hi"
    assert fakes["accounting"].success_calls[0][3].cache == "miss"


async def test_execute_cache_disabled_key_never_touches_embedding_or_cache_ports():
    provider = FakeProviderPort(
        response=ProviderCompletion(
            raw_body={"choices": [], "usage": {}},
            usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        )
    )
    use_case, fakes = _use_case(provider=provider)  # default key: cache disabled

    await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _virtual_key(),
    )

    assert fakes["embedding"].calls == []
    assert fakes["cache"].stored == []


async def test_execute_upstream_error_never_stores_a_cache_entry():
    provider = FakeProviderPort(error=UpstreamError("alpha", "boom", retryable=False))
    cache = FakeCachePort()
    use_case, fakes = _use_case(provider=provider, cache=cache)

    with pytest.raises(UpstreamError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
            _cache_enabled_key(),
        )

    assert cache.stored == []


async def test_execute_cache_lookup_embedding_failure_degrades_to_a_miss_not_a_crash():
    """docs/decisions.md ADR-024: an embedding-model error on the cache's
    *read* side must not fail a request that would otherwise succeed —
    it degrades to ordinary cache-miss behavior."""
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(response=completion)
    embedding = FakeEmbeddingPort(error=RuntimeError("embedding model exploded"))
    cache = FakeCachePort()
    use_case, fakes = _use_case(provider=provider, embedding=embedding, cache=cache)

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _cache_enabled_key(),
    )

    assert result.cache_status == "miss"
    assert result.cache_lookup_failed is True
    assert result.cache_lookup_attempted is False
    assert fakes["provider"].calls  # still got a real answer
    # No valid embedding was ever obtained, so there's nothing safe to store.
    assert cache.stored == []


async def test_execute_cache_lookup_postgres_failure_degrades_to_a_miss_not_a_crash():
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(response=completion)
    cache = FakeCachePort(candidates_error=RuntimeError("postgres is down"))
    use_case, fakes = _use_case(provider=provider, cache=cache)

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}]),
        _cache_enabled_key(),
    )

    assert result.cache_status == "miss"
    assert result.cache_lookup_failed is True
    assert fakes["provider"].calls
    assert cache.stored == []


async def test_execute_auto_classifies_then_flows_through_retry_and_failover():
    routing = FakeRoutingService(alias="smart", reason="auto: fake -> smart")
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(
        responses=[UpstreamError("alpha", "down", retryable=False), completion]
    )
    virtual_key = _virtual_key(model_allowlist=("fast", "smart", "auto"))
    use_case, fakes = _use_case(provider=provider, routing=routing)

    result = await use_case.execute(
        ChatCompletionRequest(model="auto", messages=[{"role": "user", "content": "hi"}]),
        virtual_key,
    )

    assert routing.calls == ["hi"]
    assert result.auto_alias == "smart"
    assert result.route.is_fallback is True
    assert result.route.header_value == "beta/beta-large"
    assert "auto: fake -> smart" in fakes["accounting"].success_calls[0][3].route_reason
