"""The real `ProviderPort` implementation: calls an upstream over HTTP.

Every upstream call has an explicit connect/read timeout
(PRISM_PROBLEM_STATEMENT.md §Technical Requirements: "the gateway must never
hang a client on a slow or dead provider") and never lets a raw httpx
exception escape — everything is translated to `UpstreamError` so the api
layer has one exception type to map, regardless of whether the provider
timed out, refused the connection, or returned garbage.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from prism.application.ports import ProviderCompletion
from prism.domain.entities import Provider
from prism.domain.errors import UpstreamError
from prism.domain.value_objects import Usage
from prism.observability.metrics import UPSTREAM_DURATION_SECONDS, UPSTREAM_ERRORS_TOTAL

logger = logging.getLogger(__name__)


class HttpProviderAdapter:
    def __init__(self, http_client: httpx.AsyncClient):
        self._http_client = http_client

    async def complete(
        self, *, provider: Provider, model: str, messages: list[dict[str, Any]]
    ) -> ProviderCompletion:
        url = f"{provider.base_url.rstrip('/')}/chat/completions"
        started = time.monotonic()
        try:
            response = await self._http_client.post(
                url,
                json={"model": model, "messages": messages},
                headers={"Authorization": f"Bearer {provider.api_key}"},
            )
        except httpx.TimeoutException as exc:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(provider.name, f"timed out calling {url}") from exc
        except httpx.RequestError as exc:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(provider.name, f"request to {url} failed: {exc}") from exc
        finally:
            UPSTREAM_DURATION_SECONDS.labels(provider=provider.name, model=model).observe(
                time.monotonic() - started
            )

        if response.status_code != 200:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            logger.warning(
                "upstream_non_200 provider=%s model=%s status=%s",
                provider.name,
                model,
                response.status_code,
            )
            raise UpstreamError(
                provider.name, f"{url} returned {response.status_code}: {response.text[:200]}"
            )

        try:
            body = response.json()
        except ValueError as exc:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(provider.name, "response was not valid JSON") from exc

        usage_raw = body.get("usage")
        if not isinstance(body.get("choices"), list) or not isinstance(usage_raw, dict):
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(provider.name, "response missing 'choices' or 'usage'")

        try:
            usage = Usage(
                prompt_tokens=int(usage_raw["prompt_tokens"]),
                completion_tokens=int(usage_raw["completion_tokens"]),
                total_tokens=int(usage_raw["total_tokens"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(provider.name, f"malformed usage object: {exc}") from exc

        return ProviderCompletion(raw_body=body, usage=usage)
