"""SQLAlchemy 2.0 table definitions. This is the only place in the codebase
that knows these entities are rows in Postgres — application/domain never
import from here (docs/decisions.md ADR-007).

Monetary columns are `Numeric`, not float: repeated float addition drifts
under many increments, which would directly undermine "accounting must
reconcile" (PRISM_PROBLEM_STATEMENT.md §Assessment Criteria). Domain objects
still use plain `float` (see domain/value_objects.Cost) — the float -> Decimal
conversion happens at the repository edge (repositories.py), per ADR-007:
only infrastructure knows about persistence-format concerns.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, Numeric, String, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class AccountModel(Base):
    """A self-service dashboard user (docs/decisions.md ADR-026, Milestone
    5) — not part of the original Must Have data model. Owns zero or more
    `VirtualKeyModel` rows via `VirtualKeyModel.account_id`."""

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class VirtualKeyModel(Base):
    """A synced projection of data/seed_keys.json (docs/decisions.md: Virtual
    Key Storage decision) — seed_keys.json remains the source of truth,
    upserted here at startup so usage_records/request_log get real foreign
    keys instead of an unenforced string column.

    `account_id` (ADR-026, Milestone 5) is `NULL` for every seeded tenant
    upserted from seed_keys.json — only keys created via `/register` or
    `/dashboard/keys` ever set it, which is what lets dashboard queries scope
    to "this account's own keys" with a plain `WHERE` filter."""

    __tablename__ = "virtual_keys"

    virtual_key: Mapped[str] = mapped_column(String, primary_key=True)
    team: Mapped[str] = mapped_column(String, nullable=False)
    monthly_budget_usd: Mapped[float] = mapped_column(Numeric(18, 8), nullable=False)
    rate_limit_rpm: Mapped[int] = mapped_column(Integer, nullable=False)
    model_allowlist: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False)
    cache_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cache_threshold: Mapped[float | None] = mapped_column(Numeric(5, 4), nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="active")
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class UsageRecordModel(Base):
    """Spend/token aggregate per key per calendar-month period. The atomic
    increment target for `PostgresUsageRepository.record_spend`
    (docs/decisions.md ADR-002/ADR-005)."""

    __tablename__ = "usage_records"

    virtual_key: Mapped[str] = mapped_column(
        ForeignKey("virtual_keys.virtual_key"), primary_key=True
    )
    period: Mapped[str] = mapped_column(String(7), primary_key=True)  # "YYYY-MM"
    spent_usd: Mapped[float] = mapped_column(Numeric(18, 8), nullable=False, default=0)
    requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_hits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class RequestLogModel(Base):
    """One row per *completed* transaction only — `status` in {"ok",
    "cache_hit", "upstream_error"}. Rejections are never written here
    (docs/decisions.md ADR-013; docs/DATA_MODEL.md §Request Log Entry)."""

    __tablename__ = "request_log"

    request_id: Mapped[str] = mapped_column(String, primary_key=True)
    virtual_key: Mapped[str] = mapped_column(
        ForeignKey("virtual_keys.virtual_key"), nullable=False
    )
    requested_model: Mapped[str] = mapped_column(String, nullable=False)
    resolved_provider: Mapped[str | None] = mapped_column(String, nullable=True)
    resolved_model: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[float] = mapped_column(Numeric(18, 8), nullable=False, default=0)
    cache: Mapped[str] = mapped_column(String, nullable=False)
    fallback: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    route_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    latency_ms: Mapped[float] = mapped_column(Numeric(12, 3), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class CacheEntryModel(Base):
    """One semantic-cache entry (docs/DATA_MODEL.md §Cache Entry;
    docs/decisions.md ADR-020/ADR-021). `embedding` is a plain
    `ARRAY(Float)`, not a `pgvector` column — ADR-020 documents why: this
    cache is scoped per `(virtual_key, alias)`, so any one lookup's
    candidate set is a handful of rows, not millions, and a full per-key
    scan with in-process cosine similarity (`PostgresCacheRepository`) is
    provably adequate at that scale. `alias` is the resolved *tier*
    (`fast`/`smart`), not the physical provider/model that happened to
    answer — see `CacheEntry`'s docstring for why."""

    __tablename__ = "cache_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    virtual_key: Mapped[str] = mapped_column(
        ForeignKey("virtual_keys.virtual_key"), nullable=False
    )
    alias: Mapped[str] = mapped_column(String, nullable=False)
    prompt_text: Mapped[str] = mapped_column(String, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(ARRAY(Float), nullable=False)
    response_body: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
