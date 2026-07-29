"""Domain entities for Prism, matching docs/DATA_MODEL.md.

Only the entities and fields needed through the current milestone are
implemented (see docs/roadmap.md). Fields required by DATA_MODEL.md but not
yet used anywhere (e.g. VirtualKey.status) are still modeled now, because they
are cheap, static data — only *behavior* is deferred to later milestones.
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
    alias's fallback chain (docs/roadmap.md Milestone 3). Failing over to the
    *next* candidate in the chain is a separate mechanism, driven by
    `docs/decisions.md` ADR-018's per-failure `retryable` classification, not
    by this policy — this dataclass only controls how many times, and how
    long to wait between attempts, against one provider before giving up on
    it specifically."""

    max_attempts: int
    initial_backoff_ms: int
    backoff_multiplier: float

    def __post_init__(self) -> None:
        # A chain-walk loop keyed on `range(1, max_attempts + 1)` silently
        # attempts nothing at all if this is < 1 (see docs/decisions.md
        # ADR-018) — validated here, not just at the JSON-loading edge
        # (`prism.config.seed_data`), so any other construction path (a
        # test, a future config source) fails loudly too, the same way
        # `Usage`/`Cost` validate their own invariants in `domain/value_objects.py`.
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
    """A tenant. Enforcement (auth, allowlist, rate limit, budget) arrives in
    Milestone 2 — this milestone only loads and holds the data.

    `account_id` (docs/decisions.md ADR-026, Milestone 5) is `None` for every
    seeded demo tenant — they are admin-provisioned, not self-registered, and
    have no dashboard login. It is set only for keys created through
    `/register` or `/dashboard/keys`, which is what lets the dashboard scope
    its queries to "this account's own keys" with a plain filter."""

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
    """A self-service dashboard user (docs/decisions.md ADR-026, Milestone
    5) — distinct from a `VirtualKey`. One `Account` owns zero or more
    `VirtualKey`s directly (`VirtualKey.account_id`); there is no
    organization/team layer above that. `password_hash` is a bcrypt hash,
    never the plaintext password."""

    id: int
    email: str
    password_hash: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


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
    # Total attempts across the *whole* alias chain, minus 1 — not "how many
    # times we retried the resolved provider" specifically. A primary that
    # fails once non-retryably, immediately followed by a successful
    # fallback, logs retries=1 despite zero actual same-provider retries
    # (that request failed over, it never retried). `route_reason` and
    # `fallback` are what disambiguate "retried" from "failed over" — read
    # this field alongside them, not in isolation (docs/decisions.md ADR-018).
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


@dataclass(frozen=True, slots=True)
class UsageSummary:
    """Aggregate spend/token totals for one virtual key over a window of
    calendar-month periods (docs/API_CONTRACT.md §4). `period_from`/
    `period_to` echo back the requested window verbatim (or the default
    current-month window) — they are display fields, not query keys; the
    actual summation happens over `usage_records` rows keyed by `period`
    (see `repositories.PostgresAccountingRepository.usage_summary`)."""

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
    §6) — not from `cache_entries`, which only ever holds successful cache
    candidates and has no row for a miss. `virtual_key` is `None` for the
    overall, all-keys view."""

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
    docs/decisions.md ADR-020/ADR-021). Scoped per `(virtual_key, alias)` —
    `alias` is the resolved *tier* (`fast`/`smart`), not the physical
    provider/model that happened to answer, so the cache is shared across
    whichever provider served the original response and across a literal
    `fast` request and an `auto` request that classified to `fast`
    (ADR-021). `prompt_text` is the last user message this entry was created
    from (ADR-021's cache-key-scope decision) — stored alongside the
    embedding purely for admin/debug readability, never used for matching
    itself (that's `embedding` + `domain.cache.cosine_similarity`)."""

    virtual_key: str
    alias: str
    prompt_text: str
    embedding: tuple[float, ...]
    response_body: dict[str, Any]
    hit_count: int = 0
    entry_id: int | None = None  # None until persisted; set by the repository
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
