"""Public marketing pages (docs/decisions.md ADR-026, Milestone 5 UI
expansion) — landing, pricing, docs. No auth, no DB access; content adapted
from `prism_sketch_mockups.html`.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from prism.api.deps import get_optional_account

router = APIRouter(tags=["public"])


@router.get("/", response_class=HTMLResponse)
async def landing(request: Request) -> HTMLResponse:
    account = await get_optional_account(request)
    return request.app.state.templates.TemplateResponse(
        request, "landing.html", {"account": account}
    )


@router.get("/pricing", response_class=HTMLResponse)
async def pricing(request: Request) -> HTMLResponse:
    account = await get_optional_account(request)
    return request.app.state.templates.TemplateResponse(
        request, "pricing.html", {"account": account}
    )


@router.get("/docs", response_class=HTMLResponse)
async def docs(request: Request) -> HTMLResponse:
    account = await get_optional_account(request)
    return request.app.state.templates.TemplateResponse(request, "docs.html", {"account": account})
