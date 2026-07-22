"""Integration tests against the real FastAPI app (real config loaded from
data/*.json via the real lifespan), with only the provider network call
faked (see conftest.FakeProviderPort) — verifies the full request path:
routing, header contract, error mapping."""

from __future__ import annotations

import pytest


def _body(model="fast", content="hello"):
    return {"model": model, "messages": [{"role": "user", "content": content}]}


def test_health_endpoint(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_chat_completion_header_contract(client, fake_provider):
    resp = client.post("/v1/chat/completions", json=_body())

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


def test_chat_completion_smart_alias_routes_to_large_model(client, fake_provider):
    resp = client.post("/v1/chat/completions", json=_body(model="smart"))

    assert resp.status_code == 200
    assert resp.headers["x-prism-provider"] == "alpha/alpha-large"
    assert fake_provider.calls[0]["model"] == "alpha-large"


def test_unknown_model_returns_404_with_error_body(client):
    resp = client.post("/v1/chat/completions", json=_body(model="no-such-model-xyz"))

    assert resp.status_code == 404
    error = resp.json()["error"]
    assert error["type"] == "not_found_error"
    assert "no-such-model-xyz" in error["message"]


def test_streaming_request_returns_400_invalid_request(client):
    body = _body()
    body["stream"] = True

    resp = client.post("/v1/chat/completions", json=body)

    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "invalid_request_error"


def test_missing_messages_returns_400_invalid_request(client):
    resp = client.post("/v1/chat/completions", json={"model": "fast", "messages": []})

    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "invalid_request_error"


def test_response_never_leaks_provider_api_key(client):
    resp = client.post("/v1/chat/completions", json=_body())

    assert "k1" not in resp.text
    assert "mock-key-alpha" not in resp.text
