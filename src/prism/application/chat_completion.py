"""The chat-completion use case: orchestrates alias resolution, the provider
call, and cost computation. No FastAPI, no HTTP client, no JSON parsing here
— those live in api/ and infrastructure/, so this class can be unit tested
with a fake `ProviderPort` (see tests/unit/test_chat_completion_use_case.py).

Milestone 1 scope only (docs/roadmap.md): a single provider call, no cache,
no retries, no failover, no auth/allowlist/rate-limit/budget enforcement.
Each of those is a deliberate, named gap — not an oversight — resolved in
later milestones.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from prism.application.ports import ProviderPort
from prism.domain.cost import compute_cost
from prism.domain.errors import UnknownModelError
from prism.domain.gateway_config import GatewayConfig
from prism.domain.value_objects import Cost, RouteDecision


@dataclass(frozen=True, slots=True)
class ChatCompletionRequest:
    model: str
    messages: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ChatCompletionResult:
    body: dict[str, Any]
    route: RouteDecision
    cost: Cost
    cache_status: str  # always "miss" until Milestone 4


class ChatCompletionUseCase:
    def __init__(self, gateway_config: GatewayConfig, provider_port: ProviderPort):
        self._config = gateway_config
        self._provider_port = provider_port

    async def execute(self, request: ChatCompletionRequest) -> ChatCompletionResult:
        alias = self._config.resolve_alias(request.model)
        model = alias.primary
        provider = self._config.provider_for_model(model)

        completion = await self._provider_port.complete(
            provider=provider, model=model, messages=request.messages
        )

        price = self._config.price_for_model(model)
        cost = compute_cost(completion.usage, price)
        route = RouteDecision(provider_name=provider.name, model=model, is_fallback=False)

        return ChatCompletionResult(
            body=completion.raw_body, route=route, cost=cost, cache_status="miss"
        )


__all__ = [
    "ChatCompletionRequest",
    "ChatCompletionResult",
    "ChatCompletionUseCase",
    "UnknownModelError",
]
