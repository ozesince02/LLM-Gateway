"""POST /v1/chat/completions — the data plane. Must stay OpenAI-compatible
and carry the x-prism-* header contract on every response
(docs/API_CONTRACT.md).

Milestone 2 scope: virtual-key auth, model allowlist, rate limit, and budget
enforcement (docs/roadmap.md Milestone 2), still single provider and
non-streaming, still no cache. Auth happens as a dependency (401 before the
use case ever runs); allowlist/rate-limit/budget live inside
`ChatCompletionUseCase.execute` so the whole decision chain stays unit
testable against fakes (docs/decisions.md ADR-007).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from prism.api.deps import get_current_virtual_key, get_use_case
from prism.api.schemas.chat import ChatCompletionRequestBody
from prism.application.chat_completion import ChatCompletionRequest, ChatCompletionUseCase
from prism.domain.entities import VirtualKey
from prism.domain.errors import StreamingNotSupportedError

router = APIRouter(tags=["chat"])


@router.post("/v1/chat/completions")
async def create_chat_completion(
    body: ChatCompletionRequestBody,
    virtual_key: VirtualKey = Depends(get_current_virtual_key),
    use_case: ChatCompletionUseCase = Depends(get_use_case),
) -> JSONResponse:
    if body.stream:
        raise StreamingNotSupportedError()

    request = ChatCompletionRequest(
        model=body.model,
        messages=[m.model_dump() for m in body.messages],
    )
    result = await use_case.execute(request, virtual_key)

    headers = {
        "x-prism-provider": result.route.header_value,
        "x-prism-cache": result.cache_status,
        "x-prism-fallback": "true" if result.route.is_fallback else "false",
        "x-prism-cost-usd": result.cost.formatted(),
    }
    return JSONResponse(content=result.body, headers=headers)
