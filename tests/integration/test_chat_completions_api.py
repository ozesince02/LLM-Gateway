"""Integration tests against the real FastAPI app (real config loaded from
data/*.json via the test lifespan, see conftest.py), with fakes for the
provider and every Milestone-2 port — verifies the full request path:
auth, allowlist, rate limit, budget, routing, header contract, error
mapping."""

from __future__ import annotations

import pytest

from prism.api.deps import get_use_case
from prism.application.cache_decision import CacheDecisionService
from prism.application.chat_completion import ChatCompletionUseCase
from prism.application.ports import ProviderStreamChunk
from prism.domain.entities import CacheEntry
from prism.domain.errors import UpstreamError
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


def _body(model="fast", content="hello"):
    return {"model": model, "messages": [{"role": "user", "content": content}]}


def test_health_endpoint(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_chat_completion_header_contract(client, fake_provider, auth_headers):
    resp = client.post("/v1/chat/completions", json=_body(), headers=auth_headers)

    assert resp.status_code == 200
    assert resp.headers["x-prism-provider"] == "alpha/alpha-small"
    assert resp.headers["x-prism-cache"] == "miss"
    assert resp.headers["x-prism-fallback"] == "false"

    expected_cost = (5 / 1_000_000) * 0.15 + (3 / 1_000_000) * 0.60
    assert float(resp.headers["x-prism-cost-usd"]) == pytest.approx(expected_cost, abs=1e-6)

    body = resp.json()
    assert body["choices"][0]["message"]["content"] == "hello from fake provider"
    assert body["usage"]["total_tokens"] == 8
    assert fake_provider.calls[0]["model"] == "alpha-small"


def test_chat_completion_smart_alias_routes_to_large_model(client, fake_provider, auth_headers):
    resp = client.post("/v1/chat/completions", json=_body(model="smart"), headers=auth_headers)

    assert resp.status_code == 200
    assert resp.headers["x-prism-provider"] == "alpha/alpha-large"
    assert fake_provider.calls[0]["model"] == "alpha-large"


def test_auto_alias_classifies_and_resolves_to_a_concrete_model(
    client, fake_provider, fake_routing, auth_headers
):
    # "auto" is on the research key's allowlist (data/seed_keys.json); the
    # fake routing service (tests/integration/conftest.py) classifies every
    # prompt to "fast" by default — confirms Milestone 4's auto-resolution
    # actually replaces the alias before the retry/failover chain ever runs,
    # not that "auto" is merely accepted without being resolved.
    resp = client.post("/v1/chat/completions", json=_body(model="auto"), headers=auth_headers)

    assert resp.status_code == 200
    assert resp.headers["x-prism-provider"] == "alpha/alpha-small"
    assert fake_provider.calls[0]["model"] == "alpha-small"
    assert len(fake_routing.calls) == 1


def test_cache_hit_returns_stored_response_with_zero_cost_and_no_provider_call(client):
    # search key: semantic_cache enabled, threshold 0.92 (data/seed_keys.json).
    search_headers = {"Authorization": "Bearer prism-sk-search-1a2b3c"}
    cached_entry = CacheEntry(
        virtual_key="prism-sk-search-1a2b3c",
        alias="fast",
        prompt_text="hello",
        embedding=(1.0, 0.0, 0.0),  # matches FakeEmbeddingPort's fixed vector
        response_body={
            "id": "chatcmpl-cached",
            "choices": [{"message": {"role": "assistant", "content": "cached answer"}}],
        },
        entry_id=7,
    )
    fake_provider = FakeProviderPort()
    _override_use_case(client, provider=fake_provider, cache=FakeCachePort([cached_entry]))

    resp = client.post("/v1/chat/completions", json=_body(), headers=search_headers)

    assert resp.status_code == 200
    assert resp.headers["x-prism-cache"] == "hit"
    assert resp.headers["x-prism-cost-usd"] == "0.000000"
    assert resp.json()["id"] == "chatcmpl-cached"
    assert fake_provider.calls == []  # the whole point of a cache hit


def test_cache_miss_stores_new_entry_after_a_successful_completion(client, fake_provider):
    search_headers = {"Authorization": "Bearer prism-sk-search-1a2b3c"}
    cache = FakeCachePort()  # no seeded candidates -> guaranteed miss
    _override_use_case(client, provider=fake_provider, cache=cache)

    resp = client.post("/v1/chat/completions", json=_body(), headers=search_headers)

    assert resp.status_code == 200
    assert resp.headers["x-prism-cache"] == "miss"
    assert len(cache.stored) == 1
    assert cache.stored[0]["alias"] == "fast"
    assert cache.stored[0]["prompt_text"] == "hello"


def test_cache_disabled_for_key_never_looks_up_or_stores(client, fake_provider, auth_headers):
    # research key (the default `client`/`auth_headers` fixture):
    # semantic_cache.enabled=False in data/seed_keys.json.
    cache = FakeCachePort()
    _override_use_case(client, provider=fake_provider, cache=cache)

    resp = client.post("/v1/chat/completions", json=_body(), headers=auth_headers)

    assert resp.status_code == 200
    assert resp.headers["x-prism-cache"] == "miss"
    assert cache.stored == []


def test_unknown_model_not_on_any_allowlist_returns_403_not_404(client, auth_headers):
    # A string on no key's allowlist and not a configured alias either — the
    # allowlist check (which runs first) rejects it before resolve_alias
    # ever gets a chance to, so this is 403, not 404. This is the actual,
    # deliberate behavior: rejecting "not allowed" before "not found" avoids
    # confirming which aliases exist system-wide to an unauthorized caller.
    resp = client.post(
        "/v1/chat/completions", json=_body(model="no-such-model-xyz"), headers=auth_headers
    )

    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "model_not_allowed"


def test_streaming_chat_completion_header_contract_and_done(client, auth_headers):
    stream_chunks = [
        ProviderStreamChunk(raw={"id": "c1", "choices": [{"delta": {"content": "hello"}}]}),
        ProviderStreamChunk(
            raw={"id": "c1", "choices": [{"delta": {}, "finish_reason": "stop"}]},
            usage=Usage(prompt_tokens=5, completion_tokens=3, total_tokens=8),
        ),
    ]
    fake_accounting = FakeAccountingPort()
    _override_use_case(
        client,
        provider=FakeProviderPort(stream_outcomes=[stream_chunks]),
        accounting=fake_accounting,
    )

    body = _body()
    body["stream"] = True
    resp = client.post("/v1/chat/completions", json=body, headers=auth_headers)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["x-prism-provider"] == "alpha/alpha-small"
    assert resp.headers["x-prism-cache"] == "miss"
    assert resp.headers["x-prism-fallback"] == "false"
    assert "x-prism-cost-usd" not in resp.headers

    text = resp.text
    assert '"content": "hello"' in text
    assert text.rstrip().endswith("data: [DONE]")

    assert len(fake_accounting.success_calls) == 1
    _, cost, usage, entry, cache_hit = fake_accounting.success_calls[0]
    assert cache_hit is False
    assert usage.total_tokens == 8
    assert entry.status == "ok"


def test_streaming_chat_completion_fallback_sets_header_true(client, auth_headers):
    success_chunk = ProviderStreamChunk(
        raw={"id": "c1", "choices": [{"delta": {}, "finish_reason": "stop"}]},
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    provider = FakeProviderPort(
        stream_outcomes=[
            [UpstreamError("alpha", "down (injected)", retryable=False)],
            [success_chunk],
        ]
    )
    _override_use_case(client, provider=provider)

    body = _body()
    body["stream"] = True
    resp = client.post("/v1/chat/completions", json=body, headers=auth_headers)

    assert resp.status_code == 200
    assert resp.headers["x-prism-provider"] == "beta/beta-small"
    assert resp.headers["x-prism-fallback"] == "true"


def test_streaming_chat_completion_pre_stream_rejection_returns_normal_json_error(
    client, auth_headers
):
    """A failure before the first chunk (every candidate in the chain
    exhausted) must look exactly like a non-streaming rejection — a normal
    JSON 502, not a partially-started SSE response (docs/decisions.md
    ADR-018)."""
    # retryable=False so this exercises "every candidate in the chain
    # failed" without also waiting out the real config's retry backoff
    # (that timing is already covered by the zero-backoff unit tests in
    # tests/unit/test_streaming.py).
    provider = FakeProviderPort(
        stream_outcomes=[[UpstreamError("alpha", "boom", retryable=False)]]
    )
    _override_use_case(client, provider=provider)

    body = _body()
    body["stream"] = True
    resp = client.post("/v1/chat/completions", json=body, headers=auth_headers)

    assert resp.status_code == 502
    assert resp.json()["error"]["type"] == "upstream_error"


def test_missing_messages_returns_400_invalid_request(client, auth_headers):
    resp = client.post(
        "/v1/chat/completions", json={"model": "fast", "messages": []}, headers=auth_headers
    )

    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "invalid_request_error"


def test_response_never_leaks_provider_api_key(client, auth_headers):
    resp = client.post("/v1/chat/completions", json=_body(), headers=auth_headers)

    assert "k1" not in resp.text
    assert "mock-key-alpha" not in resp.text


def test_missing_authorization_header_returns_401(client):
    resp = client.post("/v1/chat/completions", json=_body())

    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"


def test_unknown_virtual_key_returns_401(client):
    resp = client.post(
        "/v1/chat/completions",
        json=_body(),
        headers={"Authorization": "Bearer definitely-not-a-real-key"},
    )

    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"


def test_malformed_authorization_header_returns_401(client):
    resp = client.post(
        "/v1/chat/completions", json=_body(), headers={"Authorization": "NotBearer xyz"}
    )

    assert resp.status_code == 401


def test_model_not_on_allowlist_returns_403(client):
    # search team's allowlist is ("fast",) only — data/seed_keys.json.
    resp = client.post(
        "/v1/chat/completions",
        json=_body(model="smart"),
        headers={"Authorization": "Bearer prism-sk-search-1a2b3c"},
    )

    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "model_not_allowed"


def _override_use_case(client, **port_overrides) -> None:
    """Rebuilds the client's use case with one port swapped, via the same
    dependency_overrides seam conftest.py's `client` fixture already sets
    up — lets a single test force a specific rejection without a dedicated
    fixture for every combination."""
    gateway_config = client.app.state.gateway_config
    use_case = ChatCompletionUseCase(
        gateway_config,
        port_overrides.get("provider", FakeProviderPort()),
        port_overrides.get("rate_limiter", FakeRateLimiterPort()),
        port_overrides.get("budget", FakeBudgetPort()),
        port_overrides.get("accounting", FakeAccountingPort()),
        port_overrides.get("embedding", FakeEmbeddingPort()),
        port_overrides.get("cache", FakeCachePort()),
        CacheDecisionService(),
        port_overrides.get("routing", FakeRoutingService()),
    )
    client.app.dependency_overrides[get_use_case] = lambda: use_case


def test_rate_limit_exceeded_returns_429(client, auth_headers):
    _override_use_case(client, rate_limiter=FakeRateLimiterPort(admit=False))

    resp = client.post("/v1/chat/completions", json=_body(), headers=auth_headers)

    assert resp.status_code == 429
    assert resp.json()["error"]["type"] == "rate_limit_exceeded"


def test_budget_exceeded_returns_402(client, auth_headers):
    _override_use_case(client, budget=FakeBudgetPort(has_budget=False))

    resp = client.post("/v1/chat/completions", json=_body(), headers=auth_headers)

    assert resp.status_code == 402
    assert resp.json()["error"]["type"] == "budget_exceeded"


def test_rejections_are_counted_in_metrics_not_logged_to_request_log(client, fake_accounting):
    """End-to-end regression test for ADR-013 through the real HTTP layer:
    a 401 must never produce a request_log row, and must show up in
    /metrics instead."""
    resp = client.post(
        "/v1/chat/completions",
        json=_body(),
        headers={"Authorization": "Bearer not-a-real-key"},
    )
    assert resp.status_code == 401
    assert fake_accounting.success_calls == []
    assert fake_accounting.upstream_error_calls == []

    metrics_resp = client.get("/metrics")
    assert 'prism_rejections_total{reason="auth"}' in metrics_resp.text
