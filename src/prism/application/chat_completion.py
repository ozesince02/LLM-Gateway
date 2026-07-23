"""The chat-completion use case: orchestrates auth-adjacent enforcement
(allowlist, rate limit, budget), the provider call, cost computation, and
durable accounting. No FastAPI, no Redis client, no SQLAlchemy session here
— those live in api/ and infrastructure/, so this class can be unit tested
with fakes for every port (see tests/unit/test_chat_completion_use_case.py).

Milestone 2 scope (docs/roadmap.md): virtual-key allowlist, Redis-backed rate
limit and budget admission, atomic Postgres usage accounting, and a request
log entry for every *completed* transaction. Authentication itself happens
one layer up (api/deps.get_current_virtual_key) before this is ever invoked
— by the time `execute` runs, the caller is already a known VirtualKey.

Fixed check order (docs/architecture.md): allowlist -> rate limit -> budget
-> resolve alias/provider -> call upstream. Each rejection raises *before*
any persistence call, which is what makes ADR-013 ("rejections are observed
via metrics/logs, never written to Postgres") true by construction rather
than something every call site has to remember.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

from prism.application.ports import (
    BudgetPort,
    ProviderPort,
    RateLimiterPort,
    RequestLogPort,
    UsageRepositoryPort,
)
from prism.domain.cost import compute_cost
from prism.domain.entities import RequestLogEntry, VirtualKey
from prism.domain.errors import (
    BudgetExceededError,
    ModelNotAllowedError,
    RateLimitExceededError,
    UpstreamError,
)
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
    def __init__(
        self,
        gateway_config: GatewayConfig,
        provider_port: ProviderPort,
        rate_limiter: RateLimiterPort,
        budget: BudgetPort,
        usage_repository: UsageRepositoryPort,
        request_log: RequestLogPort,
    ):
        self._config = gateway_config
        self._provider_port = provider_port
        self._rate_limiter = rate_limiter
        self._budget = budget
        self._usage_repository = usage_repository
        self._request_log = request_log

    async def execute(
        self, request: ChatCompletionRequest, virtual_key: VirtualKey
    ) -> ChatCompletionResult:
        # Allowlist is checked against the raw alias string as sent, before
        # any attempt to resolve it — an unrecognized alias is rejected the
        # same way as a disallowed real one, so this never confirms which
        # aliases exist system-wide to a caller not entitled to use them.
        if not virtual_key.allows_model(request.model):
            raise ModelNotAllowedError(request.model)

        if not await self._rate_limiter.admit(virtual_key):
            raise RateLimitExceededError(virtual_key.virtual_key)

        if not await self._budget.has_budget_remaining(virtual_key):
            raise BudgetExceededError(virtual_key.virtual_key, virtual_key.monthly_budget_usd)

        alias = self._config.resolve_alias(request.model)
        model = alias.primary
        provider = self._config.provider_for_model(model)

        request_id = f"req_{uuid.uuid4().hex[:20]}"
        started = time.monotonic()
        try:
            completion = await self._provider_port.complete(
                provider=provider, model=model, messages=request.messages
            )
        except UpstreamError:
            # Reached the provider, so this is a completed transaction, not
            # an admission-time rejection (ADR-013) — it gets a log row.
            await self._request_log.record(
                RequestLogEntry(
                    request_id=request_id,
                    virtual_key=virtual_key.virtual_key,
                    requested_model=request.model,
                    status="upstream_error",
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    cache="miss",
                    fallback=False,
                    latency_ms=(time.monotonic() - started) * 1000,
                    resolved_provider=provider.name,
                    resolved_model=model,
                )
            )
            raise

        latency_ms = (time.monotonic() - started) * 1000
        price = self._config.price_for_model(model)
        cost = compute_cost(completion.usage, price)
        route = RouteDecision(provider_name=provider.name, model=model, is_fallback=False)

        # Postgres is the durable, atomic source of truth; the Redis fast-path
        # counter is synced immediately after, so the next request's
        # admission check sees this spend (docs/decisions.md ADR-003).
        await self._usage_repository.record_spend(
            virtual_key, cost, completion.usage, cache_hit=False
        )
        await self._budget.record_spend(virtual_key, cost)
        await self._request_log.record(
            RequestLogEntry(
                request_id=request_id,
                virtual_key=virtual_key.virtual_key,
                requested_model=request.model,
                status="ok",
                prompt_tokens=completion.usage.prompt_tokens,
                completion_tokens=completion.usage.completion_tokens,
                cost_usd=cost.usd,
                cache="miss",
                fallback=route.is_fallback,
                latency_ms=latency_ms,
                resolved_provider=provider.name,
                resolved_model=model,
            )
        )

        return ChatCompletionResult(
            body=completion.raw_body, route=route, cost=cost, cache_status="miss"
        )


__all__ = ["ChatCompletionRequest", "ChatCompletionResult", "ChatCompletionUseCase"]
