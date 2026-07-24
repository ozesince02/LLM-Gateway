"""POST /v1/chat/completions — the data plane. Must stay OpenAI-compatible
and carry the x-prism-* header contract on every response
(docs/API_CONTRACT.md).

Milestone 3 scope: SSE streaming pass-through plus retry-with-backoff and
failover across an alias's fallback chain (docs/roadmap.md Milestone 3),
still no cache. Auth happens as a dependency (401 before the use case ever
runs); allowlist/rate-limit/budget/retry/failover live inside
`ChatCompletionUseCase` so the whole decision chain stays unit testable
against fakes (docs/decisions.md ADR-007).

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
from prism.application.chat_completion import ChatCompletionRequest, ChatCompletionUseCase
from prism.domain.entities import VirtualKey
from prism.domain.value_objects import RouteDecision
from prism.observability.metrics import FALLBACK_TOTAL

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
        return StreamingResponse(
            use_case.forward_stream(handle),
            media_type="text/event-stream",
            headers=_stream_headers(handle.route),
        )

    result = await use_case.execute(request, virtual_key)
    _observe_fallback(result.route)

    headers = {
        "x-prism-provider": result.route.header_value,
        "x-prism-cache": result.cache_status,
        "x-prism-fallback": "true" if result.route.is_fallback else "false",
        "x-prism-cost-usd": result.cost.formatted(),
    }
    return JSONResponse(content=result.body, headers=headers)
