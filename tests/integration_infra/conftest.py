"""Fixtures for the opt-in `integration_infra` suite (docs/decisions.md: Test
Strategy decision) — the only tests in the repo that touch real Postgres/
Redis. Not run by default (`pytest`'s default `addopts` excludes the
`integration_infra` marker, see pyproject.toml); run explicitly with:

    docker compose up -d postgres redis
    pytest -m integration_infra

Connects via `settings.database_url` / `settings.redis_url`, i.e. the same
`PRISM_DATABASE_URL` / `PRISM_REDIS_URL` env vars the app itself reads —
defaults match docker-compose's published host ports (5432/6379), so no
extra configuration is needed when Postgres/Redis are already up via
`docker compose up -d postgres redis`. Assumes the schema is already
migrated (`alembic upgrade head` — the gateway container's entrypoint does
this automatically; run it by hand if testing against bare `postgres`/`redis`
containers with no gateway ever started against them).
"""

from __future__ import annotations

import uuid

import pytest
import redis.asyncio as redis

from prism.config.settings import get_settings
from prism.domain.entities import RateLimit, SemanticCacheConfig, VirtualKey
from prism.infrastructure.db.engine import create_engine, create_session_factory
from prism.infrastructure.db.repositories import VirtualKeyRepository


@pytest.fixture(scope="session")
def settings():
    # Session-scoped, not the pytest default of function-scoped: purely a
    # pydantic-settings env-var read with no per-test mutation anywhere in
    # this suite (confirmed - nothing here monkeypatches env vars), and
    # test_semantic_cache_real_embeddings.py's module-scoped `embedder`
    # fixture (deliberately module-scoped so the real sentence-transformers
    # model loads once per module, not once per test) needs to depend on a
    # fixture at least as broad as itself - pytest enforces this as a hard
    # ScopeMismatch error, not just a warning, as of pytest 9.
    return get_settings()


@pytest.fixture
async def session_factory(settings):
    engine = create_engine(settings.database_url)
    factory = create_session_factory(engine)
    yield factory
    await engine.dispose()


@pytest.fixture
async def redis_client(settings):
    client = redis.from_url(settings.redis_url, decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
async def throwaway_virtual_key(session_factory):
    """A freshly named VirtualKey, persisted to Postgres so
    usage_records/request_log foreign keys resolve, isolated from every
    other test run by a random suffix — concurrency tests need a key no
    other concurrently-running test is also writing to."""
    key = VirtualKey(
        virtual_key=f"test-{uuid.uuid4().hex[:12]}",
        team="integration-infra-test",
        monthly_budget_usd=1_000_000.0,
        rate_limit=RateLimit(requests_per_minute=1_000_000),
        model_allowlist=("fast",),
        semantic_cache=SemanticCacheConfig(enabled=False),
    )
    await VirtualKeyRepository(session_factory).upsert_all({key.virtual_key: key})
    return key
