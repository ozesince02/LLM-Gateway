"""FastAPI application factory. Config/seed data is loaded exactly once, at
startup (via the ASGI lifespan handler), and handed to a single
`ChatCompletionUseCase` instance stored on `app.state` — request handlers
never re-read JSON files or re-construct dependencies per request.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from sentence_transformers import SentenceTransformer
from starlette.middleware.sessions import SessionMiddleware

from prism.api.error_handlers import register_error_handlers
from prism.api.middleware.logging import RequestLoggingMiddleware
from prism.api.routers import admin, auth, chat, dashboard, health, metrics, public
from prism.application.cache_decision import CacheDecisionService
from prism.application.chat_completion import ChatCompletionUseCase
from prism.application.routing_service import RoutingExample, RoutingService
from prism.config.logging import setup_logging
from prism.config.seed_data import load_all, load_routing_examples
from prism.config.settings import get_settings
from prism.domain.errors import ConfigError
from prism.infrastructure.cache.budget import RedisBudgetAdapter
from prism.infrastructure.cache.circuit_breaker import CircuitBreaker
from prism.infrastructure.cache.rate_limiter import RedisRateLimiterAdapter
from prism.infrastructure.cache.redis_client import create_redis_client
from prism.infrastructure.db.account_repository import AccountRepository
from prism.infrastructure.db.engine import create_engine, create_session_factory
from prism.infrastructure.db.repositories import (
    PostgresAccountingRepository,
    PostgresCacheRepository,
    VirtualKeyRepository,
    current_period,
)
from prism.infrastructure.embeddings.sentence_transformer_embedder import (
    SentenceTransformerEmbedder,
)
from prism.infrastructure.providers.http_provider import HttpProviderAdapter

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"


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

    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    redis_client = create_redis_client(settings.redis_url)
    # One breaker shared by both Redis adapters: they hit the same Redis
    # instance, and "is Redis reachable" is a single fact, not two
    # independently-tracked ones (docs/decisions.md ADR-012).
    redis_breaker = CircuitBreaker(
        failure_threshold=settings.redis_circuit_breaker_failure_threshold,
        reset_timeout_s=settings.redis_circuit_breaker_reset_timeout_s,
    )

    virtual_key_repo = VirtualKeyRepository(session_factory)
    accounting = PostgresAccountingRepository(session_factory)
    account_repo = AccountRepository(session_factory)
    rate_limiter = RedisRateLimiterAdapter(redis_client, redis_breaker)
    budget_port = RedisBudgetAdapter(redis_client, redis_breaker)

    # Idempotent sync of seed_keys.json into Postgres — seed_keys.json stays
    # the source of truth (docs/decisions.md: Virtual Key Storage decision).
    await virtual_key_repo.upsert_all(virtual_keys)

    # Self-service keys (docs/decisions.md ADR-026) created in a *previous*
    # process lifetime aren't in seed_keys.json at all — without this, a
    # gateway restart would make every self-registered key 401 on the data
    # plane until its owner happened to hit "rotate". Merged into the same
    # dict seed keys already populate, so app.state.virtual_keys is one
    # complete hot-path table regardless of a key's origin.
    for key in await account_repo.list_all_self_service_keys():
        virtual_keys[key.virtual_key] = key

    # Warm each key's Redis fast-path budget counter from Postgres's durable
    # current-month spend. Without this, a gateway restart combined with a
    # cold/flushed Redis would silently reset the fast-path counter to 0,
    # letting a near-exhausted key burst past its cap until Postgres and
    # Redis happened to re-converge (docs/decisions.md ADR-015).
    period = current_period()
    for key in virtual_keys.values():
        spent = await accounting.get_current_spend(key.virtual_key, period)
        if spent:
            await budget_port.set_current_spend(key.virtual_key, spent)

    # Embedding model loaded once, synchronously, before the app accepts
    # traffic — a few seconds of startup latency here is the right trade
    # for never touching the model hub again at request time
    # (docs/decisions.md ADR-004/ADR-020), and there's no concurrent
    # request-serving happening yet for this to block.
    embedder = SentenceTransformerEmbedder(SentenceTransformer(settings.embedding_model_name))
    cache_port = PostgresCacheRepository(session_factory)
    cache_decision = CacheDecisionService()

    if gateway_config.auto_route is None:
        raise ConfigError(
            f"{settings.gateway_config_path}: no 'auto' alias (route_by_difficulty) "
            "configured, but the auto router requires one"
        )
    routing_examples_raw = load_routing_examples(settings.routing_examples_path)
    # Embedded concurrently, not one sequential `await` per example — each
    # embed() call is offloaded to the thread pool (docs/decisions.md
    # ADR-001), so awaiting them one at a time leaves that pool at
    # concurrency 1 for no reason during what's otherwise a one-time,
    # startup-blocking cost.
    example_embeddings = await asyncio.gather(
        *(embedder.embed(prompt) for prompt, _tier in routing_examples_raw)
    )
    routing_examples = [
        RoutingExample(prompt=prompt, tier=tier, embedding=embedding)
        for (prompt, tier), embedding in zip(
            routing_examples_raw, example_embeddings, strict=True
        )
    ]
    routing_service = RoutingService(
        routing_examples, gateway_config.auto_route, embedder, k=settings.routing_knn_k
    )
    logger.info("routing_examples_loaded count=%d", len(routing_examples))

    use_case = ChatCompletionUseCase(
        gateway_config,
        HttpProviderAdapter(http_client),
        rate_limiter,
        budget_port,
        accounting,
        embedder,
        cache_port,
        cache_decision,
        routing_service,
    )

    app.state.settings = settings
    app.state.gateway_config = gateway_config
    app.state.virtual_keys = virtual_keys
    app.state.use_case = use_case
    app.state.http_client = http_client
    app.state.db_engine = engine
    app.state.redis_client = redis_client
    app.state.accounting_repo = accounting
    app.state.account_repo = account_repo
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    yield

    await http_client.aclose()
    await redis_client.aclose()
    await engine.dispose()


def create_app(lifespan_fn=lifespan) -> FastAPI:
    """`lifespan_fn` is injectable so tests can swap in a lifespan that
    skips real Postgres/Redis and wires fakes instead (see
    tests/integration/conftest.py) while still exercising the exact same
    routers, middleware, and error handlers as production — the same
    ports-and-adapters seam ADR-007 uses everywhere else, applied to the app
    factory itself."""
    app = FastAPI(title="Prism", version="0.1.0", lifespan=lifespan_fn)
    app.add_middleware(RequestLoggingMiddleware)
    # Signs the self-service account/admin session cookie (docs/decisions.md
    # ADR-026) — set up outside the lifespan since middleware wiring happens
    # at app-construction time, not per-request; a fresh get_settings() call
    # here is fine, pydantic-settings reads env vars idempotently.
    app.add_middleware(SessionMiddleware, secret_key=get_settings().session_secret_key)
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(chat.router)
    app.include_router(public.router)
    app.include_router(auth.router)
    app.include_router(dashboard.router)
    app.include_router(admin.router)
    return app


app = create_app()
