"""Exercises `ChatCompletionUseCase.prepare_stream`/`forward_stream` against
`FakeProviderPort`'s scripted `stream_outcomes` — no HTTP, no real SSE
framing, no Docker (docs/roadmap.md Milestone 3). Mirrors
test_chat_completion_use_case.py's fakes-only approach, extended to the
streaming two-phase API (docs/decisions.md ADR-018): `prepare_stream` runs
allowlist/rate-limit/budget plus retry/failover up through the first chunk;
`forward_stream` re-serializes the rest as SSE and owns accounting.
"""

from __future__ import annotations

import json
import time

import pytest

from prism.application.cache_decision import CacheDecisionService
from prism.application.chat_completion import (
    ChatCompletionRequest,
    ChatCompletionUseCase,
    StreamHandle,
)
from prism.application.ports import ProviderStreamChunk
from prism.domain.entities import (
    ModelAlias,
    ModelPrice,
    Provider,
    RateLimit,
    RetryPolicy,
    SemanticCacheConfig,
    VirtualKey,
)
from prism.domain.errors import ModelNotAllowedError, UpstreamError
from prism.domain.gateway_config import GatewayConfig
from prism.domain.value_objects import RouteDecision, Usage
from tests.fakes import (
    FakeAccountingPort,
    FakeBudgetPort,
    FakeCachePort,
    FakeEmbeddingPort,
    FakeProviderPort,
    FakeRateLimiterPort,
    FakeRoutingService,
)

_FAST_RETRY_POLICY = RetryPolicy(max_attempts=3, initial_backoff_ms=0, backoff_multiplier=1)


def _gateway_config() -> GatewayConfig:
    return GatewayConfig(
        providers={
            "alpha": Provider(name="alpha", base_url="http://alpha/v1", api_key="k1"),
            "beta": Provider(name="beta", base_url="http://beta/v1", api_key="k2"),
        },
        model_aliases={
            "fast": ModelAlias(alias="fast", primary="alpha-small", fallbacks=("beta-small",)),
        },
        model_prices={
            "alpha-small": ModelPrice(model="alpha-small", input_per_1m=0.15, output_per_1m=0.60),
            "beta-small": ModelPrice(model="beta-small", input_per_1m=0.10, output_per_1m=0.40),
        },
        retry_policy=_FAST_RETRY_POLICY,
    )


def _virtual_key(**overrides) -> VirtualKey:
    defaults = dict(
        virtual_key="test-key",
        team="test-team",
        monthly_budget_usd=50.0,
        rate_limit=RateLimit(requests_per_minute=60),
        model_allowlist=("fast",),
        semantic_cache=SemanticCacheConfig(enabled=False),
    )
    defaults.update(overrides)
    return VirtualKey(**defaults)


def _use_case(provider: FakeProviderPort) -> tuple[ChatCompletionUseCase, dict]:
    fakes = {
        "provider": provider,
        "rate_limiter": FakeRateLimiterPort(),
        "budget": FakeBudgetPort(),
        "accounting": FakeAccountingPort(),
        "embedding": FakeEmbeddingPort(),
        "cache": FakeCachePort(),
        "routing": FakeRoutingService(),
    }
    use_case = ChatCompletionUseCase(
        _gateway_config(),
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


def _request() -> ChatCompletionRequest:
    return ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}])


async def _collect(use_case: ChatCompletionUseCase, handle) -> list[bytes]:
    return [chunk async for chunk in use_case.forward_stream(handle)]


async def test_stream_happy_path_forwards_chunks_and_terminates_with_done():
    chunks = [
        ProviderStreamChunk(raw={"id": "c1", "choices": [{"delta": {"content": "hi"}}]}),
        ProviderStreamChunk(raw={"id": "c1", "choices": [{"delta": {"content": " there"}}]}),
        ProviderStreamChunk(
            raw={"id": "c1", "choices": [{"delta": {}, "finish_reason": "stop"}]},
            usage=Usage(prompt_tokens=5, completion_tokens=2, total_tokens=7),
        ),
    ]
    provider = FakeProviderPort(stream_outcomes=[chunks])
    use_case, fakes = _use_case(provider)

    handle = await use_case.prepare_stream(_request(), _virtual_key())
    assert handle.route.is_fallback is False
    assert handle.route.header_value == "alpha/alpha-small"

    frames = await _collect(use_case, handle)

    assert frames[-1] == b"data: [DONE]\n\n"
    assert len(frames) == 4  # 3 chunks + terminal [DONE]
    payload_0 = json.loads(frames[0].decode().removeprefix("data: ").strip())
    assert payload_0 == chunks[0].raw

    assert len(fakes["accounting"].success_calls) == 1
    _, cost, usage, entry, cache_hit = fakes["accounting"].success_calls[0]
    assert cache_hit is False
    assert usage.total_tokens == 7
    assert cost.usd == pytest.approx((5 / 1_000_000) * 0.15 + (2 / 1_000_000) * 0.60)
    assert entry.status == "ok"
    assert entry.retries == 0
    assert len(fakes["budget"].record_calls) == 1


async def test_prepare_stream_retries_transient_failure_then_succeeds():
    success_chunk = ProviderStreamChunk(
        raw={"id": "c1", "choices": []},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(
        stream_outcomes=[
            [UpstreamError("alpha", "transient blip", retryable=True)],
            [UpstreamError("alpha", "transient blip", retryable=True)],
            [success_chunk],
        ]
    )
    use_case, fakes = _use_case(provider)

    handle = await use_case.prepare_stream(_request(), _virtual_key())

    assert handle.attempts == 3
    assert handle.route.is_fallback is False
    assert len(fakes["provider"].stream_calls) == 3
    assert all(c["provider"].name == "alpha" for c in fakes["provider"].stream_calls)


async def test_prepare_stream_non_retryable_failure_fails_over_to_next_provider():
    success_chunk = ProviderStreamChunk(
        raw={"id": "c1", "choices": []},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(
        stream_outcomes=[
            [UpstreamError("alpha", "down (injected)", retryable=False)],
            [success_chunk],
        ]
    )
    use_case, fakes = _use_case(provider)

    handle = await use_case.prepare_stream(_request(), _virtual_key())

    assert handle.route.is_fallback is True
    assert handle.route.header_value == "beta/beta-small"
    assert len(fakes["provider"].stream_calls) == 2
    assert fakes["provider"].stream_calls[0]["provider"].name == "alpha"
    assert fakes["provider"].stream_calls[1]["provider"].name == "beta"


async def test_prepare_stream_exhausts_chain_then_raises_and_logs_upstream_error():
    provider = FakeProviderPort(
        stream_outcomes=[[UpstreamError("alpha", "boom", retryable=True)]]
    )
    use_case, fakes = _use_case(provider)

    with pytest.raises(UpstreamError):
        await use_case.prepare_stream(_request(), _virtual_key())

    # 3 attempts against alpha-small + 3 against beta-small.
    assert len(fakes["provider"].stream_calls) == 6
    assert fakes["accounting"].upstream_error_calls[0].retries == 5


async def test_forward_stream_mid_stream_failure_emits_sse_error_with_no_done():
    provider = FakeProviderPort(
        stream_outcomes=[
            [
                ProviderStreamChunk(raw={"id": "c1", "choices": [{"delta": {"content": "hi"}}]}),
                RuntimeError("connection reset to http://mock-alpha:9001/v1"),
            ]
        ]
    )
    use_case, fakes = _use_case(provider)

    handle = await use_case.prepare_stream(_request(), _virtual_key())
    frames = await _collect(use_case, handle)

    assert b"[DONE]" not in b"".join(frames)
    last_payload = json.loads(frames[-1].decode().removeprefix("data: ").strip())
    assert last_payload["error"]["type"] == "upstream_error"
    # The client-facing message must never be str(exc) — it can carry an
    # internal provider URL or raw upstream response body (docs/decisions.md
    # ADR-018), unlike the non-streaming path's already-generic 502 message.
    assert "mock-alpha" not in last_payload["error"]["message"]
    assert "connection reset" not in last_payload["error"]["message"]

    assert fakes["accounting"].success_calls == []
    assert len(fakes["accounting"].upstream_error_calls) == 1
    assert fakes["accounting"].upstream_error_calls[0].status == "upstream_error"
    assert fakes["budget"].record_calls == []


async def test_forward_stream_accounting_tail_failure_after_content_sent_degrades_gracefully():
    """A bug/config error *after* the stream itself finished cleanly (e.g.
    `price_for_model` raising because a model has no price entry) must be
    treated exactly like a mid-stream provider failure — real content has
    already reached the client either way, so this must not crash the SSE
    generator with an unhandled exception (docs/decisions.md ADR-018)."""
    chunk_with_usage = ProviderStreamChunk(
        raw={"id": "c1", "choices": []},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(stream_outcomes=[[chunk_with_usage]])
    gateway_config = GatewayConfig(
        providers={"alpha": Provider(name="alpha", base_url="http://alpha/v1", api_key="k1")},
        model_aliases={"fast": ModelAlias(alias="fast", primary="alpha-small")},
        model_prices={},  # no price entry for alpha-small -> price_for_model raises
        retry_policy=_FAST_RETRY_POLICY,
    )
    fakes = {
        "provider": provider,
        "rate_limiter": FakeRateLimiterPort(),
        "budget": FakeBudgetPort(),
        "accounting": FakeAccountingPort(),
    }
    use_case = ChatCompletionUseCase(
        gateway_config,
        provider,
        fakes["rate_limiter"],
        fakes["budget"],
        fakes["accounting"],
        FakeEmbeddingPort(),
        FakeCachePort(),
        CacheDecisionService(),
        FakeRoutingService(),
    )

    handle = await use_case.prepare_stream(_request(), _virtual_key())
    frames = await _collect(use_case, handle)

    assert b"[DONE]" not in b"".join(frames)
    last_payload = json.loads(frames[-1].decode().removeprefix("data: ").strip())
    assert last_payload["error"]["type"] == "upstream_error"

    assert fakes["accounting"].success_calls == []
    assert len(fakes["accounting"].upstream_error_calls) == 1
    assert fakes["budget"].record_calls == []


async def test_forward_stream_closes_remaining_generator_on_early_client_disconnect():
    """Simulates a real client disconnecting mid-stream: closing
    `forward_stream`'s own generator early must propagate to
    `handle.remaining`, closing the upstream connection deterministically
    instead of leaving it to garbage collection (docs/decisions.md
    ADR-018)."""
    closed = []

    async def remaining_gen():
        try:
            yield ProviderStreamChunk(raw={"id": "c1", "choices": []})
            yield ProviderStreamChunk(raw={"id": "c1", "choices": []})
        finally:
            closed.append(True)

    handle = StreamHandle(
        route=RouteDecision(provider_name="alpha", model="alpha-small", is_fallback=False),
        first_chunk=ProviderStreamChunk(raw={"id": "c0", "choices": []}),
        remaining=remaining_gen(),
        request_id="req_test0000",
        started=time.monotonic(),
        attempts=1,
        route_reason="primary",
        virtual_key=_virtual_key(),
        requested_model="fast",
    )
    use_case, _ = _use_case(FakeProviderPort())

    agen = use_case.forward_stream(handle)
    await agen.__anext__()  # first_chunk bytes (already peeked by prepare_stream)
    await agen.__anext__()  # one real chunk pulled from remaining_gen — now suspended mid-body
    await agen.aclose()  # simulate the client disconnecting here

    assert closed == [True]


async def test_prepare_stream_model_not_allowed_never_opens_a_stream():
    provider = FakeProviderPort(stream_outcomes=[[]])
    use_case, fakes = _use_case(provider)
    virtual_key = _virtual_key(model_allowlist=())

    with pytest.raises(ModelNotAllowedError):
        await use_case.prepare_stream(_request(), virtual_key)

    assert fakes["provider"].stream_calls == []
