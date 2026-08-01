"""Domain entities for Prism, matching docs/DATA_MODEL.md.

Fields required by DATA_MODEL.md but not yet used anywhere (e.g.
VirtualKey.status) are still modeled now, because they are cheap, static
data — only *behavior* for them is deferred.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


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
class RetryPolicy:
    """Retry/backoff policy for one attempt against a single provider in an
    alias's fallback chain. Failing over to the *next* candidate is a
    separate mechanism, driven by ADR-018's per-failure `retryable`
    classification — this dataclass only controls how many times, and how
    long to wait, against one provider before giving up on it."""

    max_attempts: int
    initial_backoff_ms: int
    backoff_multiplier: float

    def __post_init__(self) -> None:
        # A chain-walk loop keyed on `range(1, max_attempts + 1)` silently
        # attempts nothing if this is < 1 (ADR-018) — validated here, not
        # just at the JSON-loading edge, so any construction path fails
        # loudly, same as `Usage`/`Cost` in `domain/value_objects.py`.
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.initial_backoff_ms < 0:
            raise ValueError("initial_backoff_ms cannot be negative")
        if self.backoff_multiplier <= 0:
            raise ValueError("backoff_multiplier must be positive")

    def backoff_seconds(self, attempt: int) -> float:
        """Delay before `attempt` (2-indexed: the wait before the 2nd, 3rd,
        ... attempt against the same provider). `attempt=1` never sleeps —
        there is nothing to back off from before the first try."""
        if attempt <= 1:
            return 0.0
        return (self.initial_backoff_ms / 1000) * (self.backoff_multiplier ** (attempt - 2))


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
    """A tenant.

    `account_id` (ADR-026) is `None` for every seeded demo tenant — they are
    admin-provisioned, not self-registered, and have no dashboard login. It
    is set only for keys created through `/register` or `/dashboard/keys`,
    which lets the dashboard scope queries to "this account's own keys"."""

    virtual_key: str
    team: str
    monthly_budget_usd: float
    rate_limit: RateLimit
    model_allowlist: tuple[str, ...]
    semantic_cache: SemanticCacheConfig
    status: str = "active"
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    account_id: int | None = None

    def allows_model(self, alias: str) -> bool:
        return alias in self.model_allowlist


@dataclass(frozen=True, slots=True)
class Account:
    """A self-service dashboard user (ADR-026) — distinct from a
    `VirtualKey`. One `Account` owns zero or more `VirtualKey`s directly
    (`VirtualKey.account_id`); no organization/team layer above that.
    `password_hash` is a bcrypt hash, never the plaintext password."""

    id: int
    email: str
    password_hash: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class RequestLogEntry:
    """One row in the Postgres request log — completed transactions only
    (`status` in {"ok", "cache_hit", "upstream_error"}). Rejections
    (auth/allowlist/rate-limit/budget) are deliberately never turned into one
    of these (ADR-013)."""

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
    # Total attempts across the *whole* alias chain, minus 1 — not "how many
    # times we retried the resolved provider" specifically. A primary that
    # fails once non-retryably, immediately followed by a successful
    # fallback, logs retries=1 despite zero actual same-provider retries.
    # `route_reason`/`fallback` disambiguate "retried" from "failed over" —
    # read this field alongside them, not in isolation (ADR-018).
    retries: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class UsageRecord:
    """Spend/token aggregate for one virtual key over one calendar-month
    period (e.g. "2026-07"). The row the atomic increment (ADR-002/ADR-005)
    writes to and reads from."""

    virtual_key: str
    period: str
    spent_usd: float
    requests: int
    prompt_tokens: int
    completion_tokens: int
    cache_hits: int


@dataclass(frozen=True, slots=True)
class UsageSummary:
    """Aggregate spend/token totals for one virtual key over a window of
    calendar-month periods (docs/API_CONTRACT.md §4). `period_from`/
    `period_to` echo back the requested window verbatim — display fields,
    not query keys (see `PostgresAccountingRepository.usage_summary`)."""

    virtual_key: str
    period_from: str
    period_to: str
    requests: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    cache_hits: int


@dataclass(frozen=True, slots=True)
class CacheStats:
    """Hit/miss counts derived from `request_log.cache` (docs/API_CONTRACT.md
    §6) — not from `cache_entries`, which has no row for a miss.
    `virtual_key` is `None` for the overall, all-keys view."""

    virtual_key: str | None
    hits: int
    misses: int

    @property
    def hit_rate(self) -> float:
        total = self.hits + self.misses
        return self.hits / total if total else 0.0


@dataclass(frozen=True, slots=True)
class CacheEntry:
    """One stored semantic-cache entry (docs/DATA_MODEL.md §Cache Entry;
    ADR-020/ADR-021). Scoped per `(virtual_key, alias)` — `alias` is the
    resolved *tier* (`fast`/`smart`), not the physical provider/model, so
    the cache is shared across a literal `fast` request and an `auto`
    request that classified to `fast` (ADR-021). `prompt_text` is stored for
    admin/debug readability only — matching uses `embedding` +
    `domain.cache.cosine_similarity`."""

    virtual_key: str
    alias: str
    prompt_text: str
    embedding: tuple[float, ...]
    response_body: dict[str, Any]
    hit_count: int = 0
    entry_id: int | None = None  # None until persisted; set by the repository
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
