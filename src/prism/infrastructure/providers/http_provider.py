"""The real `ProviderPort` implementation: calls an upstream over HTTP.

Every upstream call has an explicit connect/read timeout
(PRISM_PROBLEM_STATEMENT.md §Technical Requirements: "the gateway must never
hang a client on a slow or dead provider") and never lets a raw httpx
exception escape — everything is translated to `UpstreamError` so the api
layer has one exception type to map, regardless of whether the provider
timed out, refused the connection, or returned garbage.

`_is_retryable_status` is the concrete classification behind
docs/decisions.md ADR-018: a 500 (the mock's `fail_rate` injection — a
genuinely flaky blip) is worth retrying against the same provider; a 429
(rate-limited) or 502/503/504 (the mock's `down` mode uses 503 specifically)
means this provider just told us not to bother, so `ChatCompletionUseCase`
moves straight to the next candidate in the alias's fallback chain instead of
burning its retry budget against a provider that already said no.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from prism.application.ports import ProviderCompletion, ProviderStreamChunk
from prism.domain.entities import Provider
from prism.domain.errors import UpstreamError
from prism.domain.value_objects import Usage
from prism.observability.metrics import (
    UPSTREAM_DURATION_SECONDS,
    UPSTREAM_ERRORS_TOTAL,
    UPSTREAM_STREAM_DURATION_SECONDS,
)

logger = logging.getLogger(__name__)


def _is_retryable_status(status_code: int) -> bool:
    if status_code == 429:  # rate-limited: move to the next provider now
        return False
    if status_code in (502, 503, 504):  # down/unavailable: ditto
        return False
    if status_code == 500:  # generic/transient server error: worth one retry
        return True
    return False  # any other 4xx/5xx: unexpected, treat as non-retryable


def _usage_from_dict(usage_raw: Any, *, provider_name: str) -> Usage:
    if not isinstance(usage_raw, dict):
        raise UpstreamError(provider_name, "response missing 'usage'", retryable=False)
    try:
        return Usage(
            prompt_tokens=int(usage_raw["prompt_tokens"]),
            completion_tokens=int(usage_raw["completion_tokens"]),
            total_tokens=int(usage_raw["total_tokens"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamError(
            provider_name, f"malformed usage object: {exc}", retryable=False
        ) from exc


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
            raise UpstreamError(provider.name, f"timed out calling {url}", retryable=True) from exc
        except httpx.RequestError as exc:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(
                provider.name, f"request to {url} failed: {exc}", retryable=True
            ) from exc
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
                provider.name,
                f"{url} returned {response.status_code}: {response.text[:200]}",
                retryable=_is_retryable_status(response.status_code),
            )

        try:
            body = response.json()
        except ValueError as exc:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(
                provider.name, "response was not valid JSON", retryable=False
            ) from exc

        if not isinstance(body.get("choices"), list):
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(provider.name, "response missing 'choices'", retryable=False)

        usage = _usage_from_dict(body.get("usage"), provider_name=provider.name)
        return ProviderCompletion(raw_body=body, usage=usage)

    async def stream_complete(
        self, *, provider: Provider, model: str, messages: list[dict[str, Any]]
    ) -> AsyncGenerator[ProviderStreamChunk, None]:
        url = f"{provider.base_url.rstrip('/')}/chat/completions"
        started = time.monotonic()
        try:
            async with self._http_client.stream(
                "POST",
                url,
                json={"model": model, "messages": messages, "stream": True},
                headers={"Authorization": f"Bearer {provider.api_key}"},
            ) as response:
                if response.status_code != 200:
                    body = await response.aread()
                    UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
                    logger.warning(
                        "upstream_stream_non_200 provider=%s model=%s status=%s",
                        provider.name,
                        model,
                        response.status_code,
                    )
                    raise UpstreamError(
                        provider.name,
                        f"{url} returned {response.status_code}: "
                        f"{body[:200].decode('utf-8', 'replace')}",
                        retryable=_is_retryable_status(response.status_code),
                    )

                async for raw_line in response.aiter_lines():
                    line = raw_line.strip()
                    if not line or not line.startswith("data:"):
                        continue  # SSE framing blank lines / non-data fields
                    payload = line[len("data:") :].strip()
                    if payload == "[DONE]":
                        return  # gateway owns DONE-handling, not the upstream's bytes

                    try:
                        data = json.loads(payload)
                    except ValueError as exc:
                        UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
                        raise UpstreamError(
                            provider.name, f"malformed SSE chunk: {exc}", retryable=False
                        ) from exc

                    usage = None
                    if isinstance(data.get("usage"), dict):
                        usage = _usage_from_dict(data["usage"], provider_name=provider.name)
                    yield ProviderStreamChunk(raw=data, usage=usage)
        except httpx.TimeoutException as exc:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(provider.name, f"timed out calling {url}", retryable=True) from exc
        except httpx.RequestError as exc:
            UPSTREAM_ERRORS_TOTAL.labels(provider=provider.name).inc()
            raise UpstreamError(
                provider.name, f"request to {url} failed: {exc}", retryable=True
            ) from exc
        finally:
            UPSTREAM_STREAM_DURATION_SECONDS.labels(provider=provider.name, model=model).observe(
                time.monotonic() - started
            )
