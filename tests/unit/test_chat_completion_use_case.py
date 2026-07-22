"""Exercises ChatCompletionUseCase end-to-end against a fake ProviderPort —
no HTTP server, no network, no timeouts to wait out. This is the concrete
payoff of the ADR-007 layering: routing + cost logic is verified without a
live provider (PRISM_PROBLEM_STATEMENT.md §Technical Requirements: "Keep the
provider integration behind an adapter so it can be pointed at mocks in
tests")."""

from __future__ import annotations

import pytest

from prism.application.chat_completion import ChatCompletionRequest, ChatCompletionUseCase
from prism.application.ports import ProviderCompletion
from prism.domain.entities import ModelAlias, ModelPrice, Provider
from prism.domain.errors import UnknownModelError, UpstreamError
from prism.domain.gateway_config import GatewayConfig
from prism.domain.value_objects import Usage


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


async def test_execute_resolves_alias_and_calls_correct_provider():
    completion = ProviderCompletion(
        raw_body={"id": "chatcmpl-1", "choices": [], "usage": {}},
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    fake_provider = FakeProviderPort(response=completion)
    use_case = ChatCompletionUseCase(_gateway_config(), fake_provider)

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}])
    )

    assert fake_provider.calls[0]["provider"].name == "alpha"
    assert fake_provider.calls[0]["model"] == "alpha-small"
    assert result.route.header_value == "alpha/alpha-small"
    assert result.route.is_fallback is False
    assert result.cache_status == "miss"
    assert result.body is completion.raw_body


async def test_execute_computes_cost_from_provider_usage():
    completion = ProviderCompletion(
        raw_body={"choices": [], "usage": {}},
        usage=Usage(prompt_tokens=1_000_000, completion_tokens=500_000, total_tokens=1_500_000),
    )
    use_case = ChatCompletionUseCase(_gateway_config(), FakeProviderPort(response=completion))

    result = await use_case.execute(
        ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}])
    )

    assert result.cost.usd == pytest.approx(0.15 + 0.30)


async def test_execute_unknown_alias_raises_before_calling_provider():
    fake_provider = FakeProviderPort()
    use_case = ChatCompletionUseCase(_gateway_config(), fake_provider)

    with pytest.raises(UnknownModelError):
        await use_case.execute(
            ChatCompletionRequest(
                model="no-such-alias", messages=[{"role": "user", "content": "hi"}]
            )
        )
    assert fake_provider.calls == []


async def test_execute_propagates_upstream_error():
    fake_provider = FakeProviderPort(error=UpstreamError("alpha", "boom"))
    use_case = ChatCompletionUseCase(_gateway_config(), fake_provider)

    with pytest.raises(UpstreamError):
        await use_case.execute(
            ChatCompletionRequest(model="fast", messages=[{"role": "user", "content": "hi"}])
        )
