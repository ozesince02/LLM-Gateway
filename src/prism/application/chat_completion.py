"""The chat-completion use case: orchestrates auth-adjacent enforcement
(allowlist, rate limit, budget), the provider call (with retry + failover),
cost computation, and durable accounting. No FastAPI, no Redis client, no
SQLAlchemy session, no logging here — those live in api/ and infrastructure/,
so this class can be unit tested with fakes for every port (see
tests/unit/test_chat_completion_use_case.py).

Milestone 3 scope (docs/roadmap.md): retry with exponential backoff and
failover across an alias's fallback chain, for both non-streaming (`execute`)
and streaming (`prepare_stream` + `forward_stream`) requests. Milestone 2's
scope (allowlist, rate limit, budget, atomic accounting) is unchanged and
still runs first, in the same fixed order, for both paths.

Fixed check order (docs/architecture.md): allowlist -> rate limit -> budget
-> resolve alias/provider chain -> call upstream (with retry/failover). Each
rejection raises *before* any persistence call, which is what makes ADR-013
("rejections are observed via metrics/logs, never written to Postgres") true
by construction rather than something every call site has to remember.

Retry + failover (docs/decisions.md ADR-018): `_call_with_resilience` and
`_open_stream_with_resilience` walk the alias's `[primary, *fallbacks]` chain.
For each candidate, a failure classified `retryable=True` (a timeout, a
connection error, a generic 500) is retried against the *same* candidate up
to `RetryPolicy.max_attempts` times with exponential backoff; a
`retryable=False` failure (429 rate-limited, 502/503/504 down/unavailable, a
malformed response) or an exhausted retry budget advances to the next
candidate immediately. This orchestration lives here, in the application
layer, not in `HttpProviderAdapter` — "which provider, how many times" is a
policy decision this project wants testable against fakes with no real HTTP,
no real timers (ADR-007); the adapter's only job is to make one call and
classify its own failure.

Streaming's two-phase split (`prepare_stream` then `forward_stream`) exists
because retry/failover must never touch bytes already forwarded to the real
client — that would splice two providers' partial outputs together, which
PRISM_PROBLEM_STATEMENT.md §Avoid These Mistakes explicitly forbids. Pulling
the *first* chunk from a candidate is the commit point: failures before it
are retry/failover-eligible exactly like the non-streaming path (nothing has
reached the client yet); any exception raised while pulling a *later* chunk,
inside `forward_stream`, is instead surfaced as one terminal SSE error event.

Milestone 4 scope (docs/roadmap.md, docs/decisions.md ADR-020/ADR-021/
ADR-022): a semantic cache and the `auto` alias, both non-streaming only —
streaming requests skip the cache entirely (ADR-021) and `prepare_stream`
only ever needs the `auto`-classification half of this milestone, not the
cache. `_resolve_target` turns `"auto"` into a concrete, resolvable alias
*before* either the cache lookup or the retry/failover chain ever sees it —
both of Milestone 2/3's existing machinery keep working against a plain
alias string exactly as before, unaware that classification ever happened.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass
from typing import Any

from prism.application.cache_decision import CacheDecisionService
from prism.application.ports import (
    AccountingPort,
    BudgetPort,
    CachePort,
    EmbeddingPort,
    ProviderCompletion,
    ProviderPort,
    ProviderStreamChunk,
    RateLimiterPort,
)
from prism.application.routing_service import RoutingService
from prism.domain.cache import last_user_message
from prism.domain.cost import compute_cost
from prism.domain.entities import CacheEntry, Provider, RequestLogEntry, VirtualKey
from prism.domain.errors import (
    BudgetExceededError,
    ModelNotAllowedError,
    RateLimitExceededError,
    UpstreamError,
)
from prism.domain.gateway_config import GatewayConfig
from prism.domain.value_objects import Cost, RouteDecision, Usage

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ChatCompletionRequest:
    model: str
    messages: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ChatCompletionResult:
    body: dict[str, Any]
    route: RouteDecision
    cost: Cost
    cache_status: str  # "hit" | "miss"
    # True only when this request's key had caching enabled and a lookup
    # actually ran — lets api/routers/chat.py record
    # prism_cache_lookups_total without conflating "disabled" with "looked
    # up and missed" (both report cache_status="miss" otherwise).
    cache_lookup_attempted: bool = False
    # True when a cache-enabled key's lookup raised (an embedding-model or
    # Postgres hiccup) instead of completing — distinct from a genuine
    # miss. docs/decisions.md ADR-024: this degrades to "proceed as if it
    # were a miss" rather than failing the request, and this field is what
    # lets api/routers/chat.py record that degradation instead of it being
    # indistinguishable from an ordinary miss.
    cache_lookup_failed: bool = False
    # Set only when the caller's request.model was "auto" — the alias it
    # classified to (docs/decisions.md ADR-022). None for a literal
    # fast/smart request. api/routers/chat.py reads this to record
    # prism_auto_route_decisions_total without the use case importing
    # metrics itself (docs/decisions.md ADR-007).
    auto_alias: str | None = None


@dataclass(frozen=True, slots=True)
class _ChainStep:
    provider: Provider
    model: str
    is_fallback: bool


@dataclass(frozen=True, slots=True)
class StreamHandle:
    """Everything `forward_stream` needs, produced by `prepare_stream` once a
    provider has committed to serving the request (its first chunk arrived).
    Carries the already-peeked first chunk so `forward_stream` never has to
    re-enter the retry/failover decision — by this point there's a real
    upstream connection a real client is about to start receiving bytes
    from."""

    route: RouteDecision
    first_chunk: ProviderStreamChunk
    remaining: AsyncGenerator[ProviderStreamChunk, None]
    request_id: str
    started: float
    attempts: int
    route_reason: str
    virtual_key: VirtualKey
    requested_model: str
    # Mirrors ChatCompletionResult.auto_alias — set only when requested_model
    # was "auto" (docs/decisions.md ADR-022).
    auto_alias: str | None = None


def _sse_bytes(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode()


def _sse_error_bytes(message: str) -> bytes:
    payload = {"error": {"message": message, "type": "upstream_error", "code": "upstream_error"}}
    return f"data: {json.dumps(payload)}\n\n".encode()


class ChatCompletionUseCase:
    def __init__(
        self,
        gateway_config: GatewayConfig,
        provider_port: ProviderPort,
        rate_limiter: RateLimiterPort,
        budget: BudgetPort,
        accounting: AccountingPort,
        embedding_port: EmbeddingPort,
        cache_port: CachePort,
        cache_decision: CacheDecisionService,
        routing_service: RoutingService,
    ):
        self._config = gateway_config
        self._provider_port = provider_port
        self._rate_limiter = rate_limiter
        self._budget = budget
        self._accounting = accounting
        self._embedding_port = embedding_port
        self._cache_port = cache_port
        self._cache_decision = cache_decision
        self._routing_service = routing_service

    async def _resolve_target(self, request: ChatCompletionRequest) -> tuple[str, str | None]:
        """Turns `"auto"` into a concrete alias via `RoutingService`
        (docs/decisions.md ADR-022); any other value passes through
        unchanged. Returns `(alias, auto_reason)` — `auto_reason` is `None`
        for a literal `fast`/`smart` request, so callers can tell the two
        cases apart without re-checking `request.model == "auto"`."""
        if request.model != "auto":
            return request.model, None
        decision = await self._routing_service.classify(last_user_message(request.messages))
        logger.info(
            "auto_route_decision alias=%s reason=%s", decision.alias, decision.reason
        )
        return decision.alias, decision.reason

    def _chain_for(self, alias_or_model: str) -> list[_ChainStep]:
        alias = self._config.resolve_alias(alias_or_model)
        candidates = [alias.primary, *alias.fallbacks]
        return [
            _ChainStep(
                provider=self._config.provider_for_model(model),
                model=model,
                is_fallback=index > 0,
            )
            for index, model in enumerate(candidates)
        ]

    def _route_reason(
        self, step: _ChainStep, total_attempts: int, failed_candidates: list[str]
    ) -> str:
        if not step.is_fallback:
            if total_attempts == 1:
                return "primary"
            return f"primary succeeded on attempt {total_attempts}"
        # Accumulates every candidate abandoned before this one succeeded —
        # not just the immediately-preceding failure — so a chain with 2+
        # fallbacks doesn't lose the earlier ones from the persisted reason.
        return f"failover to {step.provider.name}/{step.model} after {'; '.join(failed_candidates)}"

    async def _admit_or_raise(
        self, request: ChatCompletionRequest, virtual_key: VirtualKey
    ) -> None:
        # Allowlist is checked against the raw alias string as sent, before
        # any attempt to resolve it — an unrecognized alias is rejected the
        # same way as a disallowed real one, so this never confirms which
        # aliases exist system-wide to a caller not entitled to use them.
        if not virtual_key.allows_model(request.model):
            raise ModelNotAllowedError(request.model)
        if not await self._rate_limiter.admit(virtual_key):
            raise RateLimitExceededError(virtual_key.virtual_key)
        # Runs — and can reject — before the cache lookup even exists as a
        # concept here, which means a key with zero budget left is rejected
        # even for a prompt that would have been a free ($0) cache hit.
        # Examined and deliberately kept this way, not an oversight
        # (docs/decisions.md ADR-024 point 4): admission is meant to be one
        # uniform, cache-independent gate, not a rule with a "but this one
        # would've been free" exception threaded through it.
        if not await self._budget.has_budget_remaining(virtual_key):
            raise BudgetExceededError(virtual_key.virtual_key, virtual_key.monthly_budget_usd)

    async def execute(
        self, request: ChatCompletionRequest, virtual_key: VirtualKey
    ) -> ChatCompletionResult:
        await self._admit_or_raise(request, virtual_key)
        alias, auto_reason = await self._resolve_target(request)

        request_id = f"req_{uuid.uuid4().hex[:20]}"
        started = time.monotonic()

        # Cache lookup only for non-streaming requests with caching enabled
        # for this key (docs/decisions.md ADR-021 — streaming skips the
        # cache entirely; `prepare_stream` never calls this method). A
        # `similarity_threshold` of `None` on an "enabled" key is treated as
        # disabled rather than crashing the comparison below — seed data
        # always pairs the two, but nothing enforces that at the type level.
        cache_enabled = (
            virtual_key.semantic_cache.enabled
            and virtual_key.semantic_cache.similarity_threshold is not None
        )
        query_text: str | None = None
        query_embedding: tuple[float, ...] | None = None
        cache_lookup_failed = False

        if cache_enabled:
            query_text = last_user_message(request.messages)
            try:
                query_embedding = await self._embedding_port.embed(query_text)
                candidates = await self._cache_port.candidates(
                    virtual_key=virtual_key.virtual_key, alias=alias
                )
            except Exception:
                # Best-effort, same as every other cache/accounting I/O path
                # in this codebase (ADR-016, ADR-020, ADR-024): an
                # embedding-model or Postgres hiccup on the *read* side
                # degrades to "proceed as an ordinary cache miss" rather
                # than failing a request that would otherwise succeed
                # cleanly — skipping the cache is always a safe fallback,
                # unlike skipping allowlist/rate-limit/budget would be.
                logger.warning(
                    "cache_lookup_failed request_id=%s virtual_key=%s alias=%s",
                    request_id,
                    virtual_key.virtual_key,
                    alias,
                    exc_info=True,
                )
                cache_lookup_failed = True
                query_embedding = None
            else:
                match = self._cache_decision.best_match(
                    query_embedding, candidates, virtual_key.semantic_cache.similarity_threshold
                )
                if match is not None:
                    return await self._record_cache_hit(
                        match, request, virtual_key, alias, auto_reason, request_id, started
                    )

        try:
            completion, route, attempts, chain_reason = await self._call_with_resilience(
                alias, request.messages
            )
        except UpstreamError as exc:
            # Reached at least one provider, so this is a completed
            # transaction, not an admission-time rejection (ADR-013) — it
            # gets a log row. `record_upstream_error` never raises
            # (AccountingPort's contract), so the original UpstreamError is
            # always what the caller sees, regardless of whether the write
            # succeeded.
            await self._accounting.record_upstream_error(
                RequestLogEntry(
                    request_id=request_id,
                    virtual_key=virtual_key.virtual_key,
                    requested_model=request.model,
                    status="upstream_error",
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    cache="miss",
                    fallback=False,
                    latency_ms=(time.monotonic() - started) * 1000,
                    resolved_provider=None,
                    resolved_model=None,
                    route_reason=auto_reason,
                    retries=getattr(exc, "total_attempts", 1) - 1,
                )
            )
            raise

        latency_ms = (time.monotonic() - started) * 1000
        price = self._config.price_for_model(route.model)
        cost = compute_cost(completion.usage, price)
        route_reason = f"{auto_reason}; {chain_reason}" if auto_reason else chain_reason

        # Postgres is the durable, atomic source of truth; the Redis fast-path
        # counter is synced immediately after, so the next request's
        # admission check sees this spend (docs/decisions.md ADR-003).
        # `record_success` never raises (AccountingPort's contract) — the
        # caller below always gets its result even if this write failed.
        await self._accounting.record_success(
            virtual_key,
            cost,
            completion.usage,
            RequestLogEntry(
                request_id=request_id,
                virtual_key=virtual_key.virtual_key,
                requested_model=request.model,
                status="ok",
                prompt_tokens=completion.usage.prompt_tokens,
                completion_tokens=completion.usage.completion_tokens,
                cost_usd=cost.usd,
                cache="miss",
                fallback=route.is_fallback,
                latency_ms=latency_ms,
                resolved_provider=route.provider_name,
                resolved_model=route.model,
                route_reason=route_reason,
                retries=attempts - 1,
            ),
            cache_hit=False,
        )
        # Best-effort Redis fast-path sync — RedisBudgetAdapter already never
        # raises on its own (docs/decisions.md ADR-003), so this is safe as a
        # direct call too.
        await self._budget.record_spend(virtual_key, cost)

        if cache_enabled and not cache_lookup_failed:
            # Only ever reached after a *successful* completion — errors
            # are never cached (PRISM_PROBLEM_STATEMENT.md §7). Best-effort,
            # never raises (CachePort's contract, same as AccountingPort).
            # Skipped if the lookup already failed above: without a real
            # `query_embedding` there's nothing valid to store, and a key
            # whose cache just proved flaky this request is not the moment
            # to try writing to it again.
            assert query_text is not None and query_embedding is not None
            await self._cache_port.store(
                virtual_key=virtual_key.virtual_key,
                alias=alias,
                prompt_text=query_text,
                embedding=query_embedding,
                response_body=completion.raw_body,
            )

        return ChatCompletionResult(
            body=completion.raw_body,
            route=route,
            cost=cost,
            cache_status="miss",
            cache_lookup_attempted=cache_enabled and not cache_lookup_failed,
            cache_lookup_failed=cache_lookup_failed,
            auto_alias=alias if auto_reason else None,
        )

    async def _record_cache_hit(
        self,
        match: CacheEntry,
        request: ChatCompletionRequest,
        virtual_key: VirtualKey,
        alias: str,
        auto_reason: str | None,
        request_id: str,
        started: float,
    ) -> ChatCompletionResult:
        # No real provider served this — "cache" isn't a configured
        # Provider, just a clear, honest label for the header/log
        # (docs/DATA_MODEL.md §Request Log Entry explicitly nulls
        # resolved_provider/resolved_model for cache hits; RouteDecision
        # still needs *some* string for the required x-prism-provider header).
        route = RouteDecision(provider_name="cache", model=alias, is_fallback=False)
        cost = Cost(usd=0.0)
        usage = Usage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
        latency_ms = (time.monotonic() - started) * 1000

        await self._accounting.record_success(
            virtual_key,
            cost,
            usage,
            RequestLogEntry(
                request_id=request_id,
                virtual_key=virtual_key.virtual_key,
                requested_model=request.model,
                status="cache_hit",
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                cache="hit",
                fallback=False,
                latency_ms=latency_ms,
                resolved_provider=None,
                resolved_model=None,
                route_reason=auto_reason,
                retries=0,
            ),
            cache_hit=True,
        )
        if match.entry_id is not None:
            await self._cache_port.record_hit(match.entry_id)

        return ChatCompletionResult(
            body=match.response_body,
            route=route,
            cost=cost,
            cache_status="hit",
            cache_lookup_attempted=True,
            auto_alias=alias if auto_reason else None,
        )

    async def _call_with_resilience(
        self, alias_or_model: str, messages: list[dict[str, Any]]
    ) -> tuple[ProviderCompletion, RouteDecision, int, str]:
        chain = self._chain_for(alias_or_model)
        policy = self._config.retry_policy
        total_attempts = 0
        last_exc: UpstreamError | None = None
        failed_candidates: list[str] = []

        for step in chain:
            for attempt in range(1, policy.max_attempts + 1):
                total_attempts += 1
                if attempt > 1:
                    await asyncio.sleep(policy.backoff_seconds(attempt))
                try:
                    completion = await self._provider_port.complete(
                        provider=step.provider, model=step.model, messages=messages
                    )
                except UpstreamError as exc:
                    last_exc = exc
                    if exc.retryable and attempt < policy.max_attempts:
                        continue
                    break  # exhausted or non-retryable: advance to next candidate
                route = RouteDecision(step.provider.name, step.model, step.is_fallback)
                reason = self._route_reason(step, total_attempts, failed_candidates)
                return completion, route, total_attempts, reason
            failed_candidates.append(f"{step.provider.name}/{step.model} ({last_exc})")

        assert last_exc is not None  # chain is never empty; loop above always sets it on failure
        last_exc.total_attempts = total_attempts
        raise last_exc

    async def prepare_stream(
        self, request: ChatCompletionRequest, virtual_key: VirtualKey
    ) -> StreamHandle:
        await self._admit_or_raise(request, virtual_key)
        alias, auto_reason = await self._resolve_target(request)

        request_id = f"req_{uuid.uuid4().hex[:20]}"
        started = time.monotonic()
        try:
            first_chunk, remaining, route, attempts, chain_reason = (
                await self._open_stream_with_resilience(alias, request.messages)
            )
        except UpstreamError as exc:
            await self._accounting.record_upstream_error(
                RequestLogEntry(
                    request_id=request_id,
                    virtual_key=virtual_key.virtual_key,
                    requested_model=request.model,
                    status="upstream_error",
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    cache="miss",
                    fallback=False,
                    latency_ms=(time.monotonic() - started) * 1000,
                    resolved_provider=None,
                    resolved_model=None,
                    route_reason=auto_reason,
                    retries=getattr(exc, "total_attempts", 1) - 1,
                )
            )
            raise
        route_reason = f"{auto_reason}; {chain_reason}" if auto_reason else chain_reason

        return StreamHandle(
            route=route,
            first_chunk=first_chunk,
            remaining=remaining,
            request_id=request_id,
            started=started,
            attempts=attempts,
            route_reason=route_reason,
            virtual_key=virtual_key,
            requested_model=request.model,
            auto_alias=alias if auto_reason else None,
        )

    async def _open_stream_with_resilience(
        self, alias_or_model: str, messages: list[dict[str, Any]]
    ) -> tuple[
        ProviderStreamChunk, AsyncGenerator[ProviderStreamChunk, None], RouteDecision, int, str
    ]:
        chain = self._chain_for(alias_or_model)
        policy = self._config.retry_policy
        total_attempts = 0
        last_exc: UpstreamError | None = None
        failed_candidates: list[str] = []

        for step in chain:
            for attempt in range(1, policy.max_attempts + 1):
                total_attempts += 1
                if attempt > 1:
                    await asyncio.sleep(policy.backoff_seconds(attempt))
                stream = self._provider_port.stream_complete(
                    provider=step.provider, model=step.model, messages=messages
                )
                try:
                    first_chunk = await stream.__anext__()
                except StopAsyncIteration:
                    last_exc = UpstreamError(
                        step.provider.name, "stream ended with no chunks", retryable=False
                    )
                    break  # empty stream is a data problem, not transient: advance
                except UpstreamError as exc:
                    last_exc = exc
                    if exc.retryable and attempt < policy.max_attempts:
                        continue
                    break
                route = RouteDecision(step.provider.name, step.model, step.is_fallback)
                reason = self._route_reason(step, total_attempts, failed_candidates)
                return first_chunk, stream, route, total_attempts, reason
            failed_candidates.append(f"{step.provider.name}/{step.model} ({last_exc})")

        assert last_exc is not None
        last_exc.total_attempts = total_attempts
        raise last_exc

    async def forward_stream(self, handle: StreamHandle) -> AsyncIterator[bytes]:
        """Forwards the already-committed stream to the real client as SSE,
        capturing usage from the final chunk for accounting. Any exception
        raised anywhere below the first `yield` — pulling a later chunk, or
        computing cost/writing accounting once the stream itself finished
        cleanly — is treated identically as a mid-stream failure: bytes have
        already reached the client, so retry/failover is off the table
        (would splice two providers' partial outputs), and the caller gets
        one terminal SSE error event instead of a crashed connection.

        The `finally` guarantees `handle.remaining.aclose()` runs on every
        exit path, including a real client disconnecting mid-stream — that
        arrives here as `GeneratorExit`, which `except Exception` below does
        *not* catch (by design: `GeneratorExit`/`CancelledError` derive from
        `BaseException`, and treating a client hanging up as an
        "upstream_error" would be wrong). Without the `finally`, a
        disconnect would leave the still-open upstream connection to
        non-deterministic garbage collection instead of closing it now
        (docs/decisions.md ADR-018).

        The client-facing error message is a fixed, generic string, never
        `str(exc)` — matching the same "detail in the log, not the response"
        rule `error_handlers.py`'s non-streaming `UpstreamError` handler
        already applies; `str(exc)` can contain an internal provider URL or
        raw upstream response body, which has no business reaching an
        untrusted caller.
        """
        final_usage: Usage | None = handle.first_chunk.usage
        try:
            yield _sse_bytes(handle.first_chunk.raw)

            try:
                async for chunk in handle.remaining:
                    if chunk.usage is not None:
                        final_usage = chunk.usage
                    yield _sse_bytes(chunk.raw)

                latency_ms = (time.monotonic() - handle.started) * 1000
                if final_usage is None:
                    # A real provider that omits usage on streams unless
                    # explicitly asked (docs/roadmap.md "Beyond the
                    # Capstone" §6) — the mock never does this. Content
                    # already reached the client, so this is a documented,
                    # logged gap, not a reason to error the stream.
                    logger.warning("stream_missing_usage request_id=%s", handle.request_id)
                    final_usage = Usage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
                    cost = Cost(usd=0.0)
                else:
                    price = self._config.price_for_model(handle.route.model)
                    cost = compute_cost(final_usage, price)

                await self._accounting.record_success(
                    handle.virtual_key,
                    cost,
                    final_usage,
                    RequestLogEntry(
                        request_id=handle.request_id,
                        virtual_key=handle.virtual_key.virtual_key,
                        requested_model=handle.requested_model,
                        status="ok",
                        prompt_tokens=final_usage.prompt_tokens,
                        completion_tokens=final_usage.completion_tokens,
                        cost_usd=cost.usd,
                        cache="miss",
                        fallback=handle.route.is_fallback,
                        latency_ms=latency_ms,
                        resolved_provider=handle.route.provider_name,
                        resolved_model=handle.route.model,
                        route_reason=handle.route_reason,
                        retries=handle.attempts - 1,
                    ),
                    cache_hit=False,
                )
                await self._budget.record_spend(handle.virtual_key, cost)
            except Exception as exc:
                # Covers both a provider dying mid-stream *and* a bug/config
                # error in the cost-computation/accounting tail above — both
                # happen after real content already reached the client, so
                # both get the same graceful, no-retry degrade.
                logger.warning(
                    "mid_stream_failure request_id=%s provider=%s error=%s",
                    handle.request_id,
                    handle.route.provider_name,
                    exc,
                )
                yield _sse_error_bytes("The upstream provider failed to serve this request.")
                await self._accounting.record_upstream_error(
                    RequestLogEntry(
                        request_id=handle.request_id,
                        virtual_key=handle.virtual_key.virtual_key,
                        requested_model=handle.requested_model,
                        status="upstream_error",
                        prompt_tokens=0,
                        completion_tokens=0,
                        cost_usd=0.0,
                        cache="miss",
                        fallback=handle.route.is_fallback,
                        latency_ms=(time.monotonic() - handle.started) * 1000,
                        resolved_provider=handle.route.provider_name,
                        resolved_model=handle.route.model,
                        route_reason=handle.route_reason,
                        retries=handle.attempts - 1,
                    )
                )
                return
            yield b"data: [DONE]\n\n"
        finally:
            await handle.remaining.aclose()


__all__ = [
    "ChatCompletionRequest",
    "ChatCompletionResult",
    "ChatCompletionUseCase",
    "StreamHandle",
]
