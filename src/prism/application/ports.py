"""Ports: interfaces the application layer depends on, implemented by
infrastructure. This is the seam that makes `ChatCompletionUseCase` testable
against a fake provider with no HTTP server, no network, no timeouts to wait
out (see docs/decisions.md ADR-007, docs/architecture.md).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from prism.domain.entities import Provider
from prism.domain.value_objects import Usage


@dataclass(frozen=True, slots=True)
class ProviderCompletion:
    """What a provider call returns to the use case: the raw OpenAI-shaped
    body to pass back to the caller largely unchanged, plus the usage pulled
    out of it for cost computation."""

    raw_body: dict[str, Any]
    usage: Usage


class ProviderPort(Protocol):
    async def complete(
        self, *, provider: Provider, model: str, messages: list[dict[str, Any]]
    ) -> ProviderCompletion:
        """Calls the given provider's chat completions endpoint.

        Must raise `prism.domain.errors.UpstreamError` (never let a raw
        httpx/network exception escape) on timeout, non-2xx, or a response
        missing the fields the gateway needs (choices, usage) — see
        PRISM_PROBLEM_STATEMENT.md §Technical Requirements: "Handle
        malformed upstream responses ... gracefully, with documented
        behavior."
        """
        ...
