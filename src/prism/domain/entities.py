"""Domain entities for Prism, matching docs/DATA_MODEL.md.

Only the entities and fields needed through the current milestone are
implemented (see docs/roadmap.md). Fields required by DATA_MODEL.md but not
yet used anywhere (e.g. VirtualKey.status) are still modeled now, because they
are cheap, static data — only *behavior* is deferred to later milestones.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime


@dataclass(frozen=True, slots=True)
class Provider:
    """An upstream model provider (real or mock). `api_key` is a gateway
    secret: never log it, never return it in a response or error body."""

    name: str
    base_url: str
    api_key: str

    def __repr__(self) -> str:
        # Defensive: even an accidental repr/log call must not leak the key.
        return f"Provider(name={self.name!r}, base_url={self.base_url!r}, api_key='***')"


@dataclass(frozen=True, slots=True)
class ModelAlias:
    """A caller-facing alias (e.g. "fast") resolving to a primary provider
    model with an ordered fallback chain. Fallbacks are unused until
    Milestone 3 (Streaming & Reliability) but modeled now since they're part
    of the same config record."""

    alias: str
    primary: str
    fallbacks: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AutoRouteConfig:
    """Configuration for the "auto" alias: which tier difficulty routing picks
    from. Unused until Milestone 4 (Semantic Intelligence) — parsed now so
    gateway_config.sample.json loads without special-casing "auto"."""

    simple_tier: str
    complex_tier: str


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """Price of one provider model, in USD per 1M tokens."""

    model: str
    input_per_1m: float
    output_per_1m: float


@dataclass(frozen=True, slots=True)
class RateLimit:
    requests_per_minute: int
    tokens_per_minute: int | None = None


@dataclass(frozen=True, slots=True)
class SemanticCacheConfig:
    enabled: bool
    similarity_threshold: float | None = None


@dataclass(frozen=True, slots=True)
class VirtualKey:
    """A tenant. Enforcement (auth, allowlist, rate limit, budget) arrives in
    Milestone 2 — this milestone only loads and holds the data."""

    virtual_key: str
    team: str
    monthly_budget_usd: float
    rate_limit: RateLimit
    model_allowlist: tuple[str, ...]
    semantic_cache: SemanticCacheConfig
    status: str = "active"
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def allows_model(self, alias: str) -> bool:
        return alias in self.model_allowlist


@dataclass(frozen=True, slots=True)
class RequestLogEntry:
    """One row in the Postgres request log — completed transactions only
    (`status` in {"ok", "cache_hit", "upstream_error"}). Rejections
    (auth/allowlist/rate-limit/budget) are deliberately never turned into one
    of these — see docs/decisions.md ADR-013 for why a per-rejection database
    write is a resource-exhaustion vector, not just log noise."""

    request_id: str
    virtual_key: str
    requested_model: str
    status: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    cache: str  # "hit" | "miss"
    fallback: bool
    latency_ms: float
    resolved_provider: str | None = None
    resolved_model: str | None = None
    route_reason: str | None = None
    retries: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class UsageRecord:
    """Spend/token aggregate for one virtual key over one calendar-month
    period (e.g. "2026-07"). The row this milestone's atomic increment
    (docs/decisions.md ADR-002/ADR-005) writes to and reads from."""

    virtual_key: str
    period: str
    spent_usd: float
    requests: int
    prompt_tokens: int
    completion_tokens: int
    cache_hits: int
