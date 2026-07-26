"""POST /v1/chat/completions — the data plane. Must stay OpenAI-compatible
and carry the x-prism-* header contract on every response
(docs/API_CONTRACT.md).

SSE streaming pass-through, retry-with-backoff and failover across an
alias's fallback chain (docs/roadmap.md Milestone 3), plus the semantic
cache and `auto` alias (Milestone 4, docs/decisions.md ADR-020/021/022) —
both non-streaming only, per ADR-021. Auth happens as a dependency (401
before the use case ever runs); allowlist/rate-limit/budget/retry/failover/
cache/routing all live inside `ChatCompletionUseCase` so the whole decision
chain stays unit testable against fakes (docs/decisions.md ADR-007).

Streaming uses `prepare_stream`/`forward_stream` (docs/decisions.md ADR-018)
rather than a single call: `prepare_stream` runs every check that can still
produce a normal JSON error response (allowlist, rate limit, budget, and
retry/failover up through the first chunk) *before* this handler returns a
`StreamingResponse` — a stream that fails before its first byte looks exactly
like a non-streaming rejection to the client, handled by the same
`register_error_handlers` exception mapping. Only once `prepare_stream`
succeeds is there a real streaming response to construct.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, StreamingResponse

from prism.api.deps import get_current_virtual_key, get_use_case
from prism.api.schemas.chat import ChatCompletionRequestBody
from prism.application.chat_completion import (
    ChatCompletionRequest,
    ChatCompletionResult,
    ChatCompletionUseCase,
)
from prism.domain.entities import VirtualKey
from prism.domain.value_objects import RouteDecision
from prism.observability.metrics import (
    AUTO_ROUTE_DECISIONS_TOTAL,
    CACHE_LOOKUP_FAILURES_TOTAL,
    CACHE_LOOKUPS_TOTAL,
    FALLBACK_TOTAL,
)

router = APIRouter(tags=["chat"])


def _stream_headers(route: RouteDecision) -> dict[str, str]:
    # x-prism-cost-usd is deliberately omitted here (docs/API_CONTRACT.md
    # §Streaming): headers are sent before the final usage is known.
    return {
        "x-prism-provider": route.header_value,
        "x-prism-cache": "miss",
        "x-prism-fallback": "true" if route.is_fallback else "false",
    }


def _observe_fallback(route: RouteDecision) -> None:
    if route.is_fallback:
        FALLBACK_TOTAL.labels(provider=route.provider_name).inc()


def _observe_result(result: ChatCompletionResult) -> None:
    # Recorded here in api/, not application/, same convention as
    # prism_fallback_total (docs/decisions.md ADR-021/ADR-022): the use
    # case that makes these decisions stays free of metrics I/O (ADR-007).
    _observe_fallback(result.route)
    if result.cache_lookup_attempted:
        CACHE_LOOKUPS_TOTAL.labels(result=result.cache_status).inc()
    if result.cache_lookup_failed:
        CACHE_LOOKUP_FAILURES_TOTAL.inc()
    if result.auto_alias is not None:
        AUTO_ROUTE_DECISIONS_TOTAL.labels(alias=result.auto_alias).inc()


@router.post("/v1/chat/completions", response_model=None)
async def create_chat_completion(
    body: ChatCompletionRequestBody,
    virtual_key: VirtualKey = Depends(get_current_virtual_key),
    use_case: ChatCompletionUseCase = Depends(get_use_case),
) -> JSONResponse | StreamingResponse:
    request = ChatCompletionRequest(
        model=body.model,
        messages=[m.model_dump() for m in body.messages],
    )

    if body.stream:
        handle = await use_case.prepare_stream(request, virtual_key)
        _observe_fallback(handle.route)
        if handle.auto_alias is not None:
            AUTO_ROUTE_DECISIONS_TOTAL.labels(alias=handle.auto_alias).inc()
        return StreamingResponse(
            use_case.forward_stream(handle),
            media_type="text/event-stream",
            headers=_stream_headers(handle.route),
        )

    result = await use_case.execute(request, virtual_key)
    _observe_result(result)

    headers = {
        "x-prism-provider": result.route.header_value,
        "x-prism-cache": result.cache_status,
        "x-prism-fallback": "true" if result.route.is_fallback else "false",
        "x-prism-cost-usd": result.cost.formatted(),
    }
    return JSONResponse(content=result.body, headers=headers)
