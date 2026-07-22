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
    ConfigError,
    StreamingNotSupportedError,
    UnknownModelError,
    UpstreamError,
)

logger = logging.getLogger(__name__)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(UnknownModelError)
    async def _unknown_model(request: Request, exc: UnknownModelError):
        return error_response(404, str(exc), "not_found_error", "not_found_error")

    @app.exception_handler(StreamingNotSupportedError)
    async def _streaming_not_supported(request: Request, exc: StreamingNotSupportedError):
        return error_response(400, str(exc), "invalid_request_error", "invalid_request_error")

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
