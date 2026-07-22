"""FastAPI application factory. Config/seed data is loaded exactly once, at
startup (via the ASGI lifespan handler), and handed to a single
`ChatCompletionUseCase` instance stored on `app.state` — request handlers
never re-read JSON files or re-construct dependencies per request.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from prism.api.error_handlers import register_error_handlers
from prism.api.middleware.logging import RequestLoggingMiddleware
from prism.api.routers import chat, health, metrics
from prism.application.chat_completion import ChatCompletionUseCase
from prism.config.logging import setup_logging
from prism.config.seed_data import load_all
from prism.config.settings import get_settings
from prism.infrastructure.providers.http_provider import HttpProviderAdapter

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(settings.log_level)

    gateway_config, virtual_keys = load_all(
        model_pricing_path=settings.model_pricing_path,
        seed_keys_path=settings.seed_keys_path,
        gateway_config_path=settings.gateway_config_path,
    )
    logger.info(
        "config_loaded providers=%d aliases=%d virtual_keys=%d",
        len(gateway_config.providers),
        len(gateway_config.model_aliases),
        len(virtual_keys),
    )

    timeout = httpx.Timeout(
        connect=settings.provider_connect_timeout_s,
        read=settings.provider_read_timeout_s,
        write=settings.provider_read_timeout_s,
        pool=settings.provider_connect_timeout_s,
    )
    http_client = httpx.AsyncClient(timeout=timeout)
    use_case = ChatCompletionUseCase(gateway_config, HttpProviderAdapter(http_client))

    app.state.settings = settings
    app.state.gateway_config = gateway_config
    app.state.virtual_keys = virtual_keys
    app.state.use_case = use_case
    app.state.http_client = http_client

    yield

    await http_client.aclose()


def create_app() -> FastAPI:
    app = FastAPI(title="Prism", version="0.1.0", lifespan=lifespan)
    app.add_middleware(RequestLoggingMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(chat.router)
    return app


app = create_app()
