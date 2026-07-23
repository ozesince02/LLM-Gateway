"""FastAPI dependency providers. Everything is read off `app.state`, populated
once at startup by the lifespan handler in `prism.api.app` — request handlers
never construct their own config or use-case instances."""

from __future__ import annotations

from fastapi import Header, Request

from prism.application.chat_completion import ChatCompletionUseCase
from prism.domain.entities import VirtualKey
from prism.domain.errors import AuthenticationError
from prism.domain.gateway_config import GatewayConfig


def get_gateway_config(request: Request) -> GatewayConfig:
    return request.app.state.gateway_config


def get_virtual_keys(request: Request) -> dict[str, VirtualKey]:
    return request.app.state.virtual_keys


def get_use_case(request: Request) -> ChatCompletionUseCase:
    return request.app.state.use_case


def get_current_virtual_key(
    request: Request, authorization: str | None = Header(default=None)
) -> VirtualKey:
    """Resolves `Authorization: Bearer <virtual-key>` against the in-memory
    key dict (docs/API_CONTRACT.md §Authentication) — a plain dict lookup, no
    DB round trip on the hot path, even though the same keys are also synced
    into Postgres at startup for FK integrity (docs/decisions.md: Virtual Key
    Storage decision).

    Deliberately does not distinguish "missing header" / "unknown key" /
    "disabled key" in the response body — that distinction is an enumeration
    oracle an attacker could use to fingerprint valid keys."""
    if authorization is None or not authorization.startswith("Bearer "):
        raise AuthenticationError()
    key_value = authorization.removeprefix("Bearer ").strip()
    virtual_key = get_virtual_keys(request).get(key_value)
    if virtual_key is None or virtual_key.status != "active":
        raise AuthenticationError()
    return virtual_key
