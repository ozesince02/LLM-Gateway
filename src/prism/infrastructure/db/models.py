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

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, Numeric, String, func
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class VirtualKeyModel(Base):
    """A synced projection of data/seed_keys.json (docs/decisions.md: Virtual
    Key Storage decision) — seed_keys.json remains the source of truth,
    upserted here at startup so usage_records/request_log get real foreign
    keys instead of an unenforced string column."""

    __tablename__ = "virtual_keys"

    virtual_key: Mapped[str] = mapped_column(String, primary_key=True)
    team: Mapped[str] = mapped_column(String, nullable=False)
    monthly_budget_usd: Mapped[float] = mapped_column(Numeric(18, 8), nullable=False)
    rate_limit_rpm: Mapped[int] = mapped_column(Integer, nullable=False)
    model_allowlist: Mapped[list[str]] = mapped_column(ARRAY(String), nullable=False)
    cache_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cache_threshold: Mapped[float | None] = mapped_column(Numeric(5, 4), nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="active")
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
