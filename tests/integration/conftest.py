"""Integration tests exercise the real FastAPI app — real routers, real
middleware, real error handlers, real config loaded from data/*.json — but
with a *test* lifespan (`_test_lifespan` below) instead of the production one
from `prism.api.app.lifespan`: no Postgres, no Redis, no real embedding
model, no Docker required to run `pytest` (see docs/decisions.md: Test
Strategy decision). Every port the use case depends on is a fake from
tests/fakes.py, wired in exactly like `fake_provider` already was in
Milestone 1 — each milestone since has just added a few more.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

from prism.api.app import TEMPLATES_DIR, create_app
from prism.api.deps import get_use_case
from prism.application.cache_decision import CacheDecisionService
from prism.application.chat_completion import ChatCompletionUseCase
from prism.application.ports import ProviderCompletion
from prism.config.logging import setup_logging
from prism.config.seed_data import load_all
from prism.config.settings import get_settings
from prism.domain.value_objects import Usage
from tests.fakes import (
    FakeAccountingPort,
    FakeAccountRepository,
    FakeBudgetPort,
    FakeCachePort,
    FakeEmbeddingPort,
    FakeProviderPort,
    FakeRateLimiterPort,
    FakeRoutingService,
)

# research team: allows fast/smart/auto, $500 budget — a key with enough
# headroom that ordinary test traffic never trips its (real, but generous)
# allowlist or budget on its own. data/seed_keys.json. Its semantic_cache is
# disabled, so the default `client` fixture never triggers cache logic
# unless a test explicitly overrides the virtual key or the cache port.
VALID_KEY = "prism-sk-research-4d5e6f"


@asynccontextmanager
async def _test_lifespan(app: FastAPI):
    """Loads the real seed data (plain JSON reads, no I/O dependency risk)
    but skips every Postgres/Redis/model-loading startup step from the
    production lifespan — `app.state.use_case` is left for each test to set
    via `dependency_overrides`."""
    settings = get_settings()
    setup_logging(settings.log_level)
    gateway_config, virtual_keys = load_all(
        model_pricing_path=settings.model_pricing_path,
        seed_keys_path=settings.seed_keys_path,
        gateway_config_path=settings.gateway_config_path,
    )
    app.state.settings = settings
    app.state.gateway_config = gateway_config
    app.state.virtual_keys = virtual_keys
    # Static, no per-test data — the `client` fixture below attaches the
    # per-test fake account_repo/accounting_repo directly onto app.state,
    # since some routes (docs/decisions.md ADR-026) call
    # get_account_repo(request)/get_optional_account(request) as plain
    # functions rather than through FastAPI's Depends(...) mechanism, so a
    # dependency_overrides entry alone wouldn't reach them.
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    yield


def _default_completion() -> ProviderCompletion:
    return ProviderCompletion(
        raw_body={
            "id": "chatcmpl-fake0001",
            "object": "chat.completion",
            "created": 0,
            "model": "alpha-small",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "hello from fake provider"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        },
        usage=Usage(prompt_tokens=5, completion_tokens=3, total_tokens=8),
    )


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {VALID_KEY}"}


@pytest.fixture
def fake_provider() -> FakeProviderPort:
    return FakeProviderPort(response=_default_completion())


@pytest.fixture
def fake_rate_limiter() -> FakeRateLimiterPort:
    return FakeRateLimiterPort()


@pytest.fixture
def fake_budget() -> FakeBudgetPort:
    return FakeBudgetPort()


@pytest.fixture
def fake_accounting() -> FakeAccountingPort:
    return FakeAccountingPort()


@pytest.fixture
def fake_embedding() -> FakeEmbeddingPort:
    return FakeEmbeddingPort()


@pytest.fixture
def fake_cache() -> FakeCachePort:
    return FakeCachePort()


@pytest.fixture
def fake_routing() -> FakeRoutingService:
    return FakeRoutingService()


@pytest.fixture
def fake_account_repo() -> FakeAccountRepository:
    return FakeAccountRepository()


@pytest.fixture
def client(
    fake_provider,
    fake_rate_limiter,
    fake_budget,
    fake_accounting,
    fake_embedding,
    fake_cache,
    fake_routing,
    fake_account_repo,
):
    test_app = create_app(lifespan_fn=_test_lifespan)
    with TestClient(test_app) as test_client:
        gateway_config = test_app.state.gateway_config
        fake_use_case = ChatCompletionUseCase(
            gateway_config,
            fake_provider,
            fake_rate_limiter,
            fake_budget,
            fake_accounting,
            fake_embedding,
            fake_cache,
            CacheDecisionService(),
            fake_routing,
        )
        test_app.dependency_overrides[get_use_case] = lambda: fake_use_case
        # docs/decisions.md ADR-026: account_repo/accounting_repo are read
        # directly off app.state (see _test_lifespan's docstring above) by
        # both Depends(...)-injected and plain-function-call routes, so they
        # go on app.state directly rather than through dependency_overrides.
        test_app.state.account_repo = fake_account_repo
        test_app.state.accounting_repo = fake_accounting
        yield test_client
        test_app.dependency_overrides.clear()
