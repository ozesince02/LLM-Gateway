"""Per-request logging and metrics middleware: assigns a request id, logs one
line per request (method, path, status, latency), records Prometheus metrics,
and echoes the id back as `x-request-id` for cross-referencing a client
complaint against gateway logs.

Order matters: `request_id_var` must still be set when the log line is
emitted (so `_RequestIdFilter` can stamp it), which is why the reset happens
last, in `finally`, after logging — not eagerly right after `call_next`.
"""

from __future__ import annotations

import logging
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from prism.config.logging import request_id_var
from prism.observability.metrics import REQUEST_DURATION_SECONDS, REQUESTS_TOTAL

logger = logging.getLogger(__name__)


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = uuid.uuid4().hex[:16]
        token = request_id_var.set(request_id)
        route = request.url.path
        started = time.monotonic()
        response: Response | None = None
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            duration = time.monotonic() - started
            REQUESTS_TOTAL.labels(route=route, method=request.method, status=str(status_code)).inc()
            REQUEST_DURATION_SECONDS.labels(route=route).observe(duration)
            logger.info(
                "request method=%s path=%s status=%s duration_ms=%.1f",
                request.method,
                route,
                status_code,
                duration * 1000,
            )
            if response is not None:
                response.headers["x-request-id"] = request_id
            request_id_var.reset(token)
