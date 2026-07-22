"""POST /v1/chat/completions — the data plane. Must stay OpenAI-compatible
and carry the x-prism-* header contract on every response
(docs/API_CONTRACT.md).

Milestone 1 scope: single provider, non-streaming, no auth/allowlist/rate
limit/budget enforcement, no cache (docs/roadmap.md Milestone 1). Each of
those arrives in a later milestone and is not silently faked here.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from prism.api.deps import get_use_case
from prism.api.schemas.chat import ChatCompletionRequestBody
from prism.application.chat_completion import ChatCompletionRequest, ChatCompletionUseCase
from prism.domain.errors import StreamingNotSupportedError

router = APIRouter(tags=["chat"])


@router.post("/v1/chat/completions")
async def create_chat_completion(
    body: ChatCompletionRequestBody,
    use_case: ChatCompletionUseCase = Depends(get_use_case),
) -> JSONResponse:
    if body.stream:
        raise StreamingNotSupportedError()

    request = ChatCompletionRequest(
        model=body.model,
        messages=[m.model_dump() for m in body.messages],
    )
    result = await use_case.execute(request)

    headers = {
        "x-prism-provider": result.route.header_value,
        "x-prism-cache": result.cache_status,
        "x-prism-fallback": "true" if result.route.is_fallback else "false",
        "x-prism-cost-usd": result.cost.formatted(),
    }
    return JSONResponse(content=result.body, headers=headers)
