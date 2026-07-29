"""Admin plane (docs/API_CONTRACT.md §4-6, docs/decisions.md ADR-009/
ADR-025/ADR-026): three read-only reporting APIs plus the Jinja2 ops console
(ADR-008). Auth is the single static admin token, usable either as a raw
`Authorization: Bearer` header (unchanged, for scripts/curl) or via a
one-time `/admin/login` form that stashes it in a session for the browser.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from prism.api.deps import get_accounting_repo, require_admin_session_or_token
from prism.api.schemas.admin import (
    CacheStatsResponse,
    RequestLogEntryResponse,
    UsageSummaryResponse,
)
from prism.infrastructure.db.repositories import PostgresAccountingRepository
from prism.observability.metrics import ADMIN_API_REQUESTS_TOTAL

router = APIRouter(tags=["admin"])

_DEFAULT_LOGS_LIMIT = 50
_MAX_LOGS_LIMIT = 500


@router.get("/admin/login", response_class=HTMLResponse)
async def admin_login_form(request: Request, error: str | None = None) -> HTMLResponse:
    if request.session.get("is_admin"):
        return RedirectResponse("/admin/console", status_code=303)
    return request.app.state.templates.TemplateResponse(
        request, "admin_login.html", {"error": error}
    )


@router.post("/admin/login")
async def admin_login(request: Request, token: str = Form(...)):
    settings = request.app.state.settings
    if token != settings.admin_token:
        return RedirectResponse("/admin/login?error=invalid_token", status_code=303)
    request.session["is_admin"] = True
    return RedirectResponse("/admin/console", status_code=303)


@router.get("/admin/console", response_class=HTMLResponse)
async def admin_console(
    request: Request,
    accounting_repo: PostgresAccountingRepository = Depends(get_accounting_repo),
) -> HTMLResponse:
    if not request.session.get("is_admin"):
        return RedirectResponse("/admin/login", status_code=303)

    usage = await accounting_repo.usage_summary(
        virtual_keys=None, period_from=None, period_to=None
    )
    logs = await accounting_repo.list_request_logs(virtual_keys=None, limit=_DEFAULT_LOGS_LIMIT)
    cache_stats = await accounting_repo.cache_stats(virtual_keys=None)
    return request.app.state.templates.TemplateResponse(
        request,
        "console.html",
        {"usage": usage, "logs": logs, "cache_stats": cache_stats},
    )


@router.get("/admin/usage")
async def admin_usage(
    key: str | None = None,
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = None,
    accounting_repo: PostgresAccountingRepository = Depends(get_accounting_repo),
    _: None = Depends(require_admin_session_or_token),
):
    ADMIN_API_REQUESTS_TOTAL.labels(endpoint="usage").inc()
    virtual_keys = [key] if key is not None else None
    summaries = await accounting_repo.usage_summary(
        virtual_keys=virtual_keys, period_from=from_, period_to=to
    )
    if key is not None:
        if not summaries:
            return JSONResponse(
                {"error": {"message": "Unknown key", "type": "not_found_error"}}, status_code=404
            )
        return UsageSummaryResponse.from_domain(summaries[0])
    return [UsageSummaryResponse.from_domain(s) for s in summaries]


@router.get("/admin/logs")
async def admin_logs(
    key: str | None = None,
    limit: int = _DEFAULT_LOGS_LIMIT,
    accounting_repo: PostgresAccountingRepository = Depends(get_accounting_repo),
    _: None = Depends(require_admin_session_or_token),
):
    ADMIN_API_REQUESTS_TOTAL.labels(endpoint="logs").inc()
    virtual_keys = [key] if key is not None else None
    capped_limit = min(limit, _MAX_LOGS_LIMIT)
    entries = await accounting_repo.list_request_logs(virtual_keys=virtual_keys, limit=capped_limit)
    return [RequestLogEntryResponse.from_domain(e) for e in entries]


@router.get("/admin/cache/stats")
async def admin_cache_stats(
    key: str | None = None,
    accounting_repo: PostgresAccountingRepository = Depends(get_accounting_repo),
    _: None = Depends(require_admin_session_or_token),
):
    ADMIN_API_REQUESTS_TOTAL.labels(endpoint="cache_stats").inc()
    virtual_keys = [key] if key is not None else None
    stats = await accounting_repo.cache_stats(virtual_keys=virtual_keys)
    return CacheStatsResponse.from_domain(stats)
