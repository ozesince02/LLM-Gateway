"""Maps every exception type the gateway can raise to the documented
(status, type, code) tuple from docs/API_CONTRACT.md §Error Responses.

Centralizing this here — rather than try/except in each route — means every
current and future route gets the same error shape for free, and the mapping
table is one place a reviewer can check against the spec.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError

from prism.api.schemas.errors import error_response
from prism.domain.errors import (
    AuthenticationError,
    BudgetExceededError,
    ConfigError,
    ModelNotAllowedError,
    RateLimitExceededError,
    StreamingNotSupportedError,
    UnknownModelError,
    UpstreamError,
)
from prism.observability.metrics import REJECTIONS_TOTAL

logger = logging.getLogger(__name__)


def _observe_rejection(reason: str, message: str) -> None:
    """The concrete implementation of ADR-013's "rejections are metrics/logs,
    not Postgres rows": every rejection handler below calls this instead of
    writing a request_log row. Kept here in api/, not application/, so the
    domain/application layers stay framework- and metrics-library-agnostic
    (docs/decisions.md ADR-007)."""
    REJECTIONS_TOTAL.labels(reason=reason).inc()
    logger.info("rejection reason=%s msg=%s", reason, message)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(UnknownModelError)
    async def _unknown_model(request: Request, exc: UnknownModelError):
        return error_response(404, str(exc), "not_found_error", "not_found_error")

    @app.exception_handler(StreamingNotSupportedError)
    async def _streaming_not_supported(request: Request, exc: StreamingNotSupportedError):
        return error_response(400, str(exc), "invalid_request_error", "invalid_request_error")

    @app.exception_handler(AuthenticationError)
    async def _authentication_error(request: Request, exc: AuthenticationError):
        _observe_rejection("auth", str(exc))
        return error_response(401, str(exc), "authentication_error", "authentication_error")

    @app.exception_handler(ModelNotAllowedError)
    async def _model_not_allowed(request: Request, exc: ModelNotAllowedError):
        _observe_rejection("allowlist", str(exc))
        return error_response(403, str(exc), "model_not_allowed", "model_not_allowed")

    @app.exception_handler(RateLimitExceededError)
    async def _rate_limit_exceeded(request: Request, exc: RateLimitExceededError):
        _observe_rejection("rate_limit", str(exc))
        return error_response(429, str(exc), "rate_limit_exceeded", "rate_limit_exceeded")

    @app.exception_handler(BudgetExceededError)
    async def _budget_exceeded(request: Request, exc: BudgetExceededError):
        _observe_rejection("budget", str(exc))
        return error_response(402, str(exc), "budget_exceeded", "budget_exceeded")

    @app.exception_handler(UpstreamError)
    async def _upstream_error(request: Request, exc: UpstreamError):
        logger.warning("upstream_error %s", exc)
        return error_response(
            502,
            "The upstream provider failed to serve this request.",
            "upstream_error",
            "upstream_error",
        )

    @app.exception_handler(ConfigError)
    async def _config_error(request: Request, exc: ConfigError):
        logger.error("config_error %s", exc)
        return error_response(
            500, "Internal gateway configuration error.", "internal_error", "internal_error"
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        return error_response(400, str(exc), "invalid_request_error", "invalid_request_error")

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        logger.exception("unhandled_exception")
        return error_response(500, "Internal server error.", "internal_error", "internal_error")
