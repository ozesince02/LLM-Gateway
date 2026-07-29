"""FastAPI dependency providers. Everything is read off `app.state`, populated
once at startup by the lifespan handler in `prism.api.app` — request handlers
never construct their own config or use-case instances."""

from __future__ import annotations

from fastapi import Header, Request

from prism.application.chat_completion import ChatCompletionUseCase
from prism.domain.entities import Account, VirtualKey
from prism.domain.errors import AuthenticationError
from prism.domain.gateway_config import GatewayConfig
from prism.infrastructure.db.account_repository import AccountRepository
from prism.infrastructure.db.repositories import PostgresAccountingRepository


def get_gateway_config(request: Request) -> GatewayConfig:
    return request.app.state.gateway_config


def get_virtual_keys(request: Request) -> dict[str, VirtualKey]:
    return request.app.state.virtual_keys


def get_use_case(request: Request) -> ChatCompletionUseCase:
    return request.app.state.use_case


def get_account_repo(request: Request) -> AccountRepository:
    return request.app.state.account_repo


def get_accounting_repo(request: Request) -> PostgresAccountingRepository:
    return request.app.state.accounting_repo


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


async def get_optional_account(request: Request) -> Account | None:
    """`None` if there's no signed-in account session — callers that render
    HTML (docs/decisions.md ADR-026) decide for themselves whether that means
    "redirect to /login", since a dependency can't express that the same way
    it expresses a JSON 401."""
    account_id = request.session.get("account_id")
    if account_id is None:
        return None
    return await get_account_repo(request).get_account_by_id(account_id)


async def require_account_session(request: Request) -> Account:
    """For JSON/action endpoints only (`/dashboard/refresh`, key
    create/rotate/disable) — a missing or stale session is a real
    authentication failure there, unlike `GET /dashboard` itself, which
    redirects instead of erroring."""
    account = await get_optional_account(request)
    if account is None:
        raise AuthenticationError("No active account session.")
    return account


def require_admin_session_or_token(
    request: Request, authorization: str | None = Header(default=None)
) -> None:
    """Admin JSON APIs (docs/decisions.md ADR-009/ADR-026) accept either the
    browser's admin session (set by `POST /admin/login`) or the raw static
    bearer token directly — so `scripts/smoke_test.py`/`load_test.py`/curl
    keep authenticating exactly as before, never touching the session."""
    if request.session.get("is_admin"):
        return
    settings = request.app.state.settings
    if authorization is not None and authorization.removeprefix("Bearer ").strip() == (
        settings.admin_token
    ):
        return
    raise AuthenticationError("Missing or invalid admin credentials.")
