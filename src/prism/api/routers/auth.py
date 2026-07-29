"""Self-service account registration/login/logout (docs/decisions.md
ADR-026, Milestone 5 UI expansion) — session-cookie authenticated, entirely
separate from both the data-plane's virtual-key bearer auth and the admin
plane's static token (ADR-009).

Registration provisions one starter virtual key immediately, written to
Postgres *and* directly into `app.state.virtual_keys` (ADR-026 point 3) so it
authenticates on `POST /v1/chat/completions` with no gateway restart.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError

from prism.api.deps import get_account_repo, get_optional_account
from prism.api.schemas.auth import LoginRequest, RegisterRequest
from prism.domain.entities import VirtualKey
from prism.domain.errors import DuplicateEmailError
from prism.infrastructure.auth.password import hash_password, verify_password
from prism.infrastructure.db.account_repository import (
    DEFAULT_MODEL_ALLOWLIST,
    DEFAULT_MONTHLY_BUDGET_USD,
    DEFAULT_RATE_LIMIT,
    DEFAULT_SEMANTIC_CACHE,
    generate_virtual_key,
)
from prism.observability.metrics import ACCOUNT_REGISTRATIONS_TOTAL, VIRTUAL_KEY_CREATED_TOTAL

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])


@router.get("/register", response_class=HTMLResponse)
async def register_form(request: Request, error: str | None = None) -> HTMLResponse:
    account = await get_optional_account(request)
    if account is not None:
        return RedirectResponse("/dashboard", status_code=303)
    return request.app.state.templates.TemplateResponse(
        request, "register.html", {"error": error}
    )


@router.post("/auth/register")
async def register(request: Request, email: str = Form(...), password: str = Form(...)):
    try:
        body = RegisterRequest(email=email, password=password)
    except ValidationError:
        return RedirectResponse("/register?error=weak_password", status_code=303)

    account_repo = get_account_repo(request)
    try:
        account = await account_repo.create_account(
            email=body.email, password_hash=hash_password(body.password)
        )
    except DuplicateEmailError:
        ACCOUNT_REGISTRATIONS_TOTAL.labels(outcome="duplicate_email").inc()
        return RedirectResponse("/register?error=duplicate_email", status_code=303)

    first_key = VirtualKey(
        virtual_key=generate_virtual_key(body.email.split("@")[0]),
        team=body.email.split("@")[0],
        monthly_budget_usd=DEFAULT_MONTHLY_BUDGET_USD,
        rate_limit=DEFAULT_RATE_LIMIT,
        model_allowlist=DEFAULT_MODEL_ALLOWLIST,
        semantic_cache=DEFAULT_SEMANTIC_CACHE,
        account_id=account.id,
    )
    await account_repo.create_virtual_key_for_account(account_id=account.id, key=first_key)
    # ADR-026 point 3: the in-memory hot-path dict is what get_current_virtual_key
    # (data-plane auth) actually reads — without this, the new key would 401
    # until the next gateway restart re-synced from Postgres.
    request.app.state.virtual_keys[first_key.virtual_key] = first_key

    ACCOUNT_REGISTRATIONS_TOTAL.labels(outcome="created").inc()
    VIRTUAL_KEY_CREATED_TOTAL.labels(source="registration").inc()
    logger.info("account_registered email=%s virtual_key=%s", account.email, first_key.virtual_key)

    response = RedirectResponse("/dashboard", status_code=303)
    request.session["account_id"] = account.id
    return response


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, error: str | None = None) -> HTMLResponse:
    account = await get_optional_account(request)
    if account is not None:
        return RedirectResponse("/dashboard", status_code=303)
    return request.app.state.templates.TemplateResponse(request, "login.html", {"error": error})


@router.post("/auth/login")
async def login(request: Request, email: str = Form(...), password: str = Form(...)):
    body = LoginRequest(email=email, password=password)
    account_repo = get_account_repo(request)
    account = await account_repo.get_account_by_email(body.email)
    if account is None or not verify_password(body.password, account.password_hash):
        # Deliberately the same rejection for "no such account" and "wrong
        # password" — enumeration-oracle avoidance, same posture as the
        # data-plane's AuthenticationError. InvalidCredentialsError exists so
        # a JSON-consuming caller of this same logic (tests) has a real
        # exception type to assert on; the HTML form path just redirects.
        logger.info("login_rejected email=%s", body.email)
        return RedirectResponse("/login?error=invalid_credentials", status_code=303)
    request.session["account_id"] = account.id
    return RedirectResponse("/dashboard", status_code=303)


@router.post("/auth/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)
