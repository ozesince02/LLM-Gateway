"""Request schema for POST /v1/chat/completions, matching the OpenAI wire
format we must stay compatible with (docs/API_CONTRACT.md). Pydantic lives
here, at the edge — not in the domain (ADR-007).

The response body is *not* modeled as a schema: `prism.application.
chat_completion` passes the provider's already-OpenAI-shaped body straight
through unchanged, so re-declaring its shape here would just duplicate the
provider's own contract without adding real safety — the provider adapter
already validates the minimum we depend on (`choices`, `usage`).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: str
    content: str


class ChatCompletionRequestBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
