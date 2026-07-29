"""Self-service tenant dashboard (docs/decisions.md ADR-026, Milestone 5 UI
expansion): overview stats, the signed-in account's own keys, recent
requests, and cache hit rate — the tenant-facing equivalent of the admin
console, scoped strictly to `virtual_key IN (this account's own keys)`
instead of "all tenants".
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from prism.api.deps import get_account_repo, get_accounting_repo, require_account_session
from prism.domain.entities import Account, VirtualKey
from prism.infrastructure.db.account_repository import (
    DEFAULT_MODEL_ALLOWLIST,
    DEFAULT_MONTHLY_BUDGET_USD,
    DEFAULT_RATE_LIMIT,
    DEFAULT_SEMANTIC_CACHE,
    AccountRepository,
    generate_virtual_key,
)
from prism.infrastructure.db.repositories import PostgresAccountingRepository
from prism.observability.metrics import VIRTUAL_KEY_CREATED_TOTAL

router = APIRouter(tags=["dashboard"])

_RECENT_REQUESTS_LIMIT = 20


async def _dashboard_data(
    account: Account,
    account_repo: AccountRepository,
    accounting_repo: PostgresAccountingRepository,
) -> dict:
    keys = await account_repo.list_keys_for_account(account.id)
    key_values = [k.virtual_key for k in keys]
    usage = await accounting_repo.usage_summary(
        virtual_keys=key_values, period_from=None, period_to=None
    )
    usage_by_key = {u.virtual_key: u for u in usage}
    logs = await accounting_repo.list_request_logs(
        virtual_keys=key_values, limit=_RECENT_REQUESTS_LIMIT
    )
    cache_stats = await accounting_repo.cache_stats(virtual_keys=key_values)

    total_requests = sum(u.requests for u in usage)
    total_spend = sum(u.cost_usd for u in usage)
    return {
        "keys": keys,
        "usage_by_key": usage_by_key,
        "logs": logs,
        "cache_stats": cache_stats,
        "total_requests": total_requests,
        "total_spend": total_spend,
    }


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    account_repo: AccountRepository = Depends(get_account_repo),
    accounting_repo: PostgresAccountingRepository = Depends(get_accounting_repo),
):
    account_id = request.session.get("account_id")
    if account_id is None:
        return RedirectResponse("/login", status_code=303)
    account = await account_repo.get_account_by_id(account_id)
    if account is None:
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    data = await _dashboard_data(account, account_repo, accounting_repo)
    return request.app.state.templates.TemplateResponse(
        request, "dashboard.html", {"account": account, **data}
    )


@router.get("/dashboard/refresh")
async def dashboard_refresh(
    account: Account = Depends(require_account_session),
    account_repo: AccountRepository = Depends(get_account_repo),
    accounting_repo: PostgresAccountingRepository = Depends(get_accounting_repo),
):
    data = await _dashboard_data(account, account_repo, accounting_repo)
    return JSONResponse(
        {
            "keys": [k.virtual_key for k in data["keys"]],
            "total_requests": data["total_requests"],
            "total_spend": data["total_spend"],
            "cache_hit_rate": data["cache_stats"].hit_rate,
            "recent_requests": [
                {
                    "requested_model": entry.requested_model,
                    "resolved_provider": entry.resolved_provider,
                    "status": entry.status,
                    "cache": entry.cache,
                    "latency_ms": entry.latency_ms,
                }
                for entry in data["logs"]
            ],
        }
    )


@router.post("/dashboard/keys")
async def create_key(
    request: Request,
    account: Account = Depends(require_account_session),
    account_repo: AccountRepository = Depends(get_account_repo),
):
    team = account.email.split("@")[0]
    new_key = VirtualKey(
        virtual_key=generate_virtual_key(team),
        team=team,
        monthly_budget_usd=DEFAULT_MONTHLY_BUDGET_USD,
        rate_limit=DEFAULT_RATE_LIMIT,
        model_allowlist=DEFAULT_MODEL_ALLOWLIST,
        semantic_cache=DEFAULT_SEMANTIC_CACHE,
        account_id=account.id,
    )
    await account_repo.create_virtual_key_for_account(account_id=account.id, key=new_key)
    request.app.state.virtual_keys[new_key.virtual_key] = new_key
    VIRTUAL_KEY_CREATED_TOTAL.labels(source="dashboard").inc()
    return RedirectResponse("/dashboard", status_code=303)


@router.post("/dashboard/keys/{virtual_key}/rotate")
async def rotate_key(
    virtual_key: str,
    request: Request,
    account: Account = Depends(require_account_session),
    account_repo: AccountRepository = Depends(get_account_repo),
):
    new_key = await account_repo.rotate_key(account_id=account.id, virtual_key=virtual_key)
    if new_key is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    # In-memory hot-path dict must reflect both halves of the rotation
    # (ADR-026 point 3/4): the old value stops authenticating immediately,
    # the new one starts working immediately — neither waits for a restart.
    request.app.state.virtual_keys.pop(virtual_key, None)
    request.app.state.virtual_keys[new_key.virtual_key] = new_key
    VIRTUAL_KEY_CREATED_TOTAL.labels(source="rotate").inc()
    return RedirectResponse("/dashboard", status_code=303)


@router.post("/dashboard/keys/{virtual_key}/disable")
async def disable_key(
    virtual_key: str,
    request: Request,
    account: Account = Depends(require_account_session),
    account_repo: AccountRepository = Depends(get_account_repo),
):
    disabled = await account_repo.disable_key(account_id=account.id, virtual_key=virtual_key)
    if not disabled:
        return JSONResponse({"error": "not_found"}, status_code=404)
    request.app.state.virtual_keys.pop(virtual_key, None)
    return RedirectResponse("/dashboard", status_code=303)
