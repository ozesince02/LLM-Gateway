"""FastAPI dependency providers. Everything is read off `app.state`, populated
once at startup by the lifespan handler in `prism.api.app` — request handlers
never construct their own config or use-case instances."""

from __future__ import annotations

from fastapi import Request

from prism.application.chat_completion import ChatCompletionUseCase
from prism.domain.entities import VirtualKey
from prism.domain.gateway_config import GatewayConfig


def get_gateway_config(request: Request) -> GatewayConfig:
    return request.app.state.gateway_config


def get_virtual_keys(request: Request) -> dict[str, VirtualKey]:
    return request.app.state.virtual_keys


def get_use_case(request: Request) -> ChatCompletionUseCase:
    return request.app.state.use_case
