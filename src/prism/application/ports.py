"""Ports: interfaces the application layer depends on, implemented by
infrastructure. This is the seam that makes `ChatCompletionUseCase` testable
against a fake provider with no HTTP server, no network, no timeouts to wait
out (see docs/decisions.md ADR-007, docs/architecture.md).
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any, Protocol

from prism.domain.entities import CacheEntry, Provider, RequestLogEntry, VirtualKey
from prism.domain.value_objects import Cost, Usage


@dataclass(frozen=True, slots=True)
class ProviderCompletion:
    """What a provider call returns to the use case: the raw OpenAI-shaped
    body to pass back to the caller largely unchanged, plus the usage pulled
    out of it for cost computation."""

    raw_body: dict[str, Any]
    usage: Usage


@dataclass(frozen=True, slots=True)
class ProviderStreamChunk:
    """One parsed SSE event from a streaming provider call. `usage` is
    non-`None` only on the final chunk — the mock providers always include it
    there; a real provider that omits it means every chunk's `usage` stays
    `None` and the use case records cost 0 with a logged warning."""

    raw: dict[str, Any]
    usage: Usage | None = None


class ProviderPort(Protocol):
    async def complete(
        self, *, provider: Provider, model: str, messages: list[dict[str, Any]]
    ) -> ProviderCompletion:
        """Calls the given provider's chat completions endpoint.

        Must raise `prism.domain.errors.UpstreamError` (never let a raw
        httpx/network exception escape) on timeout, non-2xx, or a response
        missing the fields the gateway needs (choices, usage) — see
        PRISM_PROBLEM_STATEMENT.md §Technical Requirements: "Handle
        malformed upstream responses ... gracefully, with documented
        behavior."
        """
        ...

    def stream_complete(
        self, *, provider: Provider, model: str, messages: list[dict[str, Any]]
    ) -> AsyncGenerator[ProviderStreamChunk, None]:
        """Opens a streaming chat completion, yielding one `ProviderStreamChunk`
        per upstream SSE event, stopping (`StopAsyncIteration`) on the
        upstream's own `data: [DONE]` — DONE-handling is gateway-owned, so a
        real provider's exact termination framing never leaks past this port.

        Must raise `UpstreamError` (ADR-018, same `retryable` classification
        as `complete`) for a failure *before* the first chunk is yielded —
        that first chunk is the commit point past which a failure is
        mid-stream, not retryable (PRISM_PROBLEM_STATEMENT.md §Avoid These
        Mistakes; see `ChatCompletionUseCase.forward_stream`).

        Typed as `AsyncGenerator`, not `AsyncIterator`, because
        `forward_stream` calls `.aclose()` on the still-open tail when the
        real client disconnects mid-stream, to deterministically close the
        upstream connection. Every implementation must be an `async def`
        generator function for exactly this reason.
        """
        ...


class RateLimiterPort(Protocol):
    async def admit(self, virtual_key: VirtualKey) -> bool:
        """True if this request is admitted under the key's
        requests-per-minute limit, False if it should be rejected.

        Backed by Redis (docs/decisions.md ADR-003), fixed-window counting.
        Must never raise on a Redis outage — implementations fail *open*
        (return True) per ADR-012, since the cost of over-admitting a rate
        limit for the duration of an outage is a bounded, self-correcting
        burst of extra traffic, not real money.
        """
        ...


class BudgetPort(Protocol):
    async def has_budget_remaining(self, virtual_key: VirtualKey) -> bool:
        """True if the key's current-month spend is still under
        `monthly_budget_usd`, per the Redis fast-path counter
        (docs/decisions.md ADR-003).

        Must never raise on a Redis outage — implementations fail *closed*
        (return False) per ADR-012, since over-admitting here costs real,
        only-partially-reversible spend.
        """
        ...

    async def record_spend(self, virtual_key: VirtualKey, cost: Cost) -> None:
        """Adds `cost` to the key's current-month Redis fast-path counter,
        keeping it in sync with the Postgres durable write
        (`UsageRepositoryPort.record_spend`) made for the same request.
        Best-effort: a failure here does not roll back the Postgres write,
        which remains the source of truth (docs/decisions.md ADR-003)."""
        ...


class AccountingPort(Protocol):
    """Durable Postgres bookkeeping for one completed request. `record_success`
    combines the usage aggregate increment and the request log insert into
    one atomic transaction (ADR-016). Only ever called for completed
    transactions (`status` in {"ok", "cache_hit", "upstream_error"}) —
    rejections are never passed here (ADR-013).

    Both write methods must never raise — implementations catch their own
    failures, log them, and record `ACCOUNTING_WRITE_FAILURES_TOTAL`
    internally (ADR-016), the same "adapter owns its own I/O failures"
    pattern as `HttpProviderAdapter`/`RedisBudgetAdapter`, kept out of
    `application/` so this layer stays free of logging/metrics I/O (ADR-007)."""

    async def record_success(
        self,
        virtual_key: VirtualKey,
        cost: Cost,
        usage: Usage,
        entry: RequestLogEntry,
        *,
        cache_hit: bool,
    ) -> None:
        """Atomically increments the key's current-month usage aggregate
        (the `INSERT ... ON CONFLICT DO UPDATE` pattern from ADR-002/ADR-005)
        and inserts the request log row, in one Postgres transaction. Never
        a read-then-write; concurrent calls for the same key must not lose
        an update."""
        ...

    async def record_upstream_error(self, entry: RequestLogEntry) -> None:
        """Inserts the request log row for a completed-but-failed upstream
        call. No usage increment — no usage was ever returned to bill for."""
        ...

    async def get_current_spend(self, virtual_key: str, period: str) -> float:
        """Durable current-month spend for `virtual_key`, read from
        Postgres. Used at startup to warm the Redis fast-path budget counter
        (docs/decisions.md ADR-015) so a gateway restart combined with a
        cold/flushed Redis can't silently reset a near-exhausted key's
        fast-path counter to 0."""
        ...


class EmbeddingPort(Protocol):
    async def embed(self, text: str) -> tuple[float, ...]:
        """Returns a dense embedding vector for `text`. Backed by a local
        model (docs/decisions.md ADR-004) whose inference is CPU-bound and
        synchronous — implementations must offload the actual call via
        `loop.run_in_executor` so it never blocks the event loop handling
        other requests (docs/decisions.md ADR-001)."""
        ...


class CachePort(Protocol):
    """Split into I/O (`candidates`/`store`/`record_hit`) with the hit/miss
    decision left to `application.cache_decision.CacheDecisionService` — kept
    unit-testable without I/O per PRISM_PROBLEM_STATEMENT.md §Technical
    Requirements (ADR-020)."""

    async def candidates(self, *, virtual_key: str, alias: str) -> list[CacheEntry]:
        """Every stored entry for this `(virtual_key, alias)` pair — no
        similarity comparison here, just the raw fetch. Scoped per key at the
        query level so a cache hit can never cross a tenant boundary
        (PRISM_PROBLEM_STATEMENT.md §Avoid These Mistakes)."""
        ...

    async def store(
        self,
        *,
        virtual_key: str,
        alias: str,
        prompt_text: str,
        embedding: tuple[float, ...],
        response_body: dict[str, Any],
    ) -> None:
        """Persists a new cache entry after a successful (never an error)
        completion. Best-effort: never raises, same pattern as
        `AccountingPort` (ADR-016)."""
        ...

    async def record_hit(self, entry_id: int) -> None:
        """Increments the matched entry's `hit_count`. Best-effort, never
        raises — same reasoning as `store`."""
        ...
