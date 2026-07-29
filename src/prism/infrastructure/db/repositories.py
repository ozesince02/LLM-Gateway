"""Postgres implementations of `AccountingPort` and the startup-only
virtual-key sync (docs/decisions.md ADR-005/ADR-016): the ORM handles the
straightforward upsert of seed data and the request-log insert, but the
usage-accounting increment is hand-rolled parameterized SQL via SQLAlchemy
Core, deliberately, so the exact atomic statement is visible and auditable
rather than hidden behind ORM session/flush semantics.

`record_success` does its usage-aggregate increment and its request-log
insert in one Postgres session with one commit — a single transaction, not
two independently-committed writes — so a crash between them can't leave
spend recorded with no corresponding log row (docs/decisions.md ADR-016).
Both write methods catch and log their own failures rather than raising: the
caller already has a real answer (or a real upstream failure) to hand back
by the time either runs, and a Postgres hiccup on the accounting write isn't
a reason to throw that answer away.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from prism.domain.entities import CacheEntry, CacheStats, RequestLogEntry, UsageSummary, VirtualKey
from prism.domain.value_objects import Cost, Usage
from prism.infrastructure.db.models import (
    CacheEntryModel,
    RequestLogModel,
    UsageRecordModel,
    VirtualKeyModel,
)
from prism.observability.metrics import ACCOUNTING_WRITE_FAILURES_TOTAL, CACHE_WRITE_FAILURES_TOTAL

logger = logging.getLogger(__name__)


def current_period() -> str:
    """Calendar-month budget period, e.g. "2026-07". A new month is simply a
    new (virtual_key, period) row — "reset-on-read" per
    PRISM_PROBLEM_STATEMENT.md §Acceptable Simplifications, no cron/reset job
    required."""
    return datetime.now(UTC).strftime("%Y-%m")


def _to_period(date_str: str) -> str:
    """Truncates an ISO date ("2026-07-01") or a bare period ("2026-07") to
    "YYYY-MM" — `usage_summary`'s admin API accepts either (docs/decisions.md
    ADR-025: usage windows are calendar-month granular, a documented limit,
    not a silent inaccuracy)."""
    return date_str[:7]


def _periods_between(period_from: str | None, period_to: str | None) -> list[str]:
    """Every "YYYY-MM" period touched by [period_from, period_to], inclusive.
    Both omitted defaults to just the current month (docs/decisions.md
    ADR-025)."""
    if period_from is None and period_to is None:
        return [current_period()]
    start = _to_period(period_from or period_to)  # type: ignore[arg-type]
    end = _to_period(period_to or period_from)  # type: ignore[arg-type]
    start_year, start_month = (int(p) for p in start.split("-"))
    end_year, end_month = (int(p) for p in end.split("-"))
    periods = []
    year, month = start_year, start_month
    while (year, month) <= (end_year, end_month):
        periods.append(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            month = 1
            year += 1
    return periods


class VirtualKeyRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self._session_factory = session_factory

    async def upsert_all(self, virtual_keys: dict[str, VirtualKey]) -> None:
        """Idempotent sync of seed_keys.json into Postgres at startup.
        seed_keys.json remains the source of truth; this table is a synced
        projection so usage_records/request_log get real foreign keys."""
        if not virtual_keys:
            return
        async with self._session_factory() as session:
            for key in virtual_keys.values():
                insert_stmt = pg_insert(VirtualKeyModel).values(
                    virtual_key=key.virtual_key,
                    team=key.team,
                    monthly_budget_usd=Decimal(str(key.monthly_budget_usd)),
                    rate_limit_rpm=key.rate_limit.requests_per_minute,
                    model_allowlist=list(key.model_allowlist),
                    cache_enabled=key.semantic_cache.enabled,
                    cache_threshold=(
                        Decimal(str(key.semantic_cache.similarity_threshold))
                        if key.semantic_cache.similarity_threshold is not None
                        else None
                    ),
                    status=key.status,
                )
                upsert_stmt = insert_stmt.on_conflict_do_update(
                    index_elements=[VirtualKeyModel.virtual_key],
                    set_={
                        "team": insert_stmt.excluded.team,
                        "monthly_budget_usd": insert_stmt.excluded.monthly_budget_usd,
                        "rate_limit_rpm": insert_stmt.excluded.rate_limit_rpm,
                        "model_allowlist": insert_stmt.excluded.model_allowlist,
                        "cache_enabled": insert_stmt.excluded.cache_enabled,
                        "cache_threshold": insert_stmt.excluded.cache_threshold,
                        "status": insert_stmt.excluded.status,
                    },
                )
                await session.execute(upsert_stmt)
            await session.commit()


_RECORD_SPEND_SQL = text(
    """
    INSERT INTO usage_records
        (virtual_key, period, spent_usd, requests, prompt_tokens, completion_tokens, cache_hits)
    VALUES
        (:virtual_key, :period, :spent_usd, 1, :prompt_tokens, :completion_tokens, :cache_hits)
    ON CONFLICT (virtual_key, period) DO UPDATE SET
        spent_usd = usage_records.spent_usd + EXCLUDED.spent_usd,
        requests = usage_records.requests + 1,
        prompt_tokens = usage_records.prompt_tokens + EXCLUDED.prompt_tokens,
        completion_tokens = usage_records.completion_tokens + EXCLUDED.completion_tokens,
        cache_hits = usage_records.cache_hits + EXCLUDED.cache_hits
    RETURNING spent_usd
    """
)

_GET_SPEND_SQL = text(
    "SELECT spent_usd FROM usage_records WHERE virtual_key = :virtual_key AND period = :period"
)


def _request_log_entity(row: RequestLogModel) -> RequestLogEntry:
    """Inverse of `_request_log_model` — used by the admin/dashboard
    read-only `list_request_logs` query (docs/decisions.md ADR-025)."""
    return RequestLogEntry(
        request_id=row.request_id,
        virtual_key=row.virtual_key,
        requested_model=row.requested_model,
        status=row.status,
        prompt_tokens=row.prompt_tokens,
        completion_tokens=row.completion_tokens,
        cost_usd=float(row.cost_usd),
        cache=row.cache,
        fallback=row.fallback,
        latency_ms=float(row.latency_ms),
        resolved_provider=row.resolved_provider,
        resolved_model=row.resolved_model,
        route_reason=row.route_reason,
        retries=row.retries,
        created_at=row.created_at,
    )


def _request_log_model(entry: RequestLogEntry) -> RequestLogModel:
    return RequestLogModel(
        request_id=entry.request_id,
        virtual_key=entry.virtual_key,
        requested_model=entry.requested_model,
        resolved_provider=entry.resolved_provider,
        resolved_model=entry.resolved_model,
        status=entry.status,
        prompt_tokens=entry.prompt_tokens,
        completion_tokens=entry.completion_tokens,
        cost_usd=Decimal(str(entry.cost_usd)),
        cache=entry.cache,
        fallback=entry.fallback,
        route_reason=entry.route_reason,
        retries=entry.retries,
        latency_ms=Decimal(str(entry.latency_ms)),
    )


class PostgresAccountingRepository:
    """The `AccountingPort` implementation. `record_success` is the
    statement docs/decisions.md ADR-002 promised for the usage increment —
    a single atomic `INSERT ... ON CONFLICT DO UPDATE` round trip, never a
    read followed by a separate write — plus the request log insert, both in
    one session and one commit (ADR-016), so the two writes for one request
    either both land or neither does.

    Both write methods catch every exception rather than let it propagate
    (see the module docstring and `AccountingPort`'s own docstring for why):
    the caller has already produced a real result to hand back, and this
    class's job is to persist that fact best-effort, not to gate the
    response on Postgres being reachable at this exact moment."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self._session_factory = session_factory

    async def record_success(
        self,
        virtual_key: VirtualKey,
        cost: Cost,
        usage: Usage,
        entry: RequestLogEntry,
        *,
        cache_hit: bool,
    ) -> None:
        try:
            async with self._session_factory() as session:
                await session.execute(
                    _RECORD_SPEND_SQL,
                    {
                        "virtual_key": virtual_key.virtual_key,
                        "period": current_period(),
                        # str(float) first, not Decimal(float) directly —
                        # avoids binding the float's exact binary
                        # representation (e.g. 0.1 ->
                        # 0.1000000000000000055511151231257827021181583404541015625)
                        # into an exact NUMERIC column.
                        "spent_usd": Decimal(str(cost.usd)),
                        "prompt_tokens": usage.prompt_tokens,
                        "completion_tokens": usage.completion_tokens,
                        "cache_hits": 1 if cache_hit else 0,
                    },
                )
                session.add(_request_log_model(entry))
                await session.commit()
        except Exception:
            logger.exception(
                "accounting_write_failed path=success request_id=%s virtual_key=%s",
                entry.request_id,
                virtual_key.virtual_key,
            )
            ACCOUNTING_WRITE_FAILURES_TOTAL.labels(path="success").inc()

    async def record_upstream_error(self, entry: RequestLogEntry) -> None:
        try:
            async with self._session_factory() as session:
                session.add(_request_log_model(entry))
                await session.commit()
        except Exception:
            logger.exception(
                "accounting_write_failed path=upstream_error request_id=%s virtual_key=%s",
                entry.request_id,
                entry.virtual_key,
            )
            ACCOUNTING_WRITE_FAILURES_TOTAL.labels(path="upstream_error").inc()

    async def get_current_spend(self, virtual_key: str, period: str) -> float:
        async with self._session_factory() as session:
            result = await session.execute(
                _GET_SPEND_SQL, {"virtual_key": virtual_key, "period": period}
            )
            row = result.first()
            return float(row[0]) if row else 0.0

    # ---- Admin/dashboard reporting (docs/decisions.md ADR-025) ----
    # Plain reads, not part of `AccountingPort` — they never flow through
    # `ChatCompletionUseCase`, so they're called directly off this concrete
    # class by the admin/dashboard routers rather than declared on a port
    # with exactly one caller and one implementation.

    async def usage_summary(
        self,
        *,
        virtual_keys: list[str] | None,
        period_from: str | None,
        period_to: str | None,
    ) -> list[UsageSummary]:
        """One `UsageSummary` per matched key, always — a key with no usage
        this window still appears, at zero, rather than being silently
        omitted (so a freshly self-registered key shows up in its own
        dashboard immediately). `virtual_keys=None` means "every key"
        (the admin console's all-tenants view)."""
        periods = _periods_between(period_from, period_to)
        period_from_label = period_from or periods[0]
        period_to_label = period_to or periods[-1]

        async with self._session_factory() as session:
            key_query = select(VirtualKeyModel.virtual_key)
            if virtual_keys is not None:
                key_query = key_query.where(VirtualKeyModel.virtual_key.in_(virtual_keys))
            keys = [row[0] for row in (await session.execute(key_query)).all()]

            if not keys:
                return []

            agg_query = (
                select(
                    UsageRecordModel.virtual_key,
                    func.sum(UsageRecordModel.requests),
                    func.sum(UsageRecordModel.prompt_tokens),
                    func.sum(UsageRecordModel.completion_tokens),
                    func.sum(UsageRecordModel.spent_usd),
                    func.sum(UsageRecordModel.cache_hits),
                )
                .where(
                    UsageRecordModel.virtual_key.in_(keys),
                    UsageRecordModel.period.in_(periods),
                )
                .group_by(UsageRecordModel.virtual_key)
            )
            aggregates = {
                row[0]: row[1:] for row in (await session.execute(agg_query)).all()
            }

        zero = (0, 0, 0, Decimal(0), 0)
        return [
            UsageSummary(
                virtual_key=key,
                period_from=period_from_label,
                period_to=period_to_label,
                requests=int(aggregates.get(key, zero)[0] or 0),
                prompt_tokens=int(aggregates.get(key, zero)[1] or 0),
                completion_tokens=int(aggregates.get(key, zero)[2] or 0),
                cost_usd=float(aggregates.get(key, zero)[3] or 0),
                cache_hits=int(aggregates.get(key, zero)[4] or 0),
            )
            for key in keys
        ]

    async def list_request_logs(
        self, *, virtual_keys: list[str] | None, limit: int
    ) -> list[RequestLogEntry]:
        """Newest first. `virtual_keys=None` means "every tenant" (admin
        console); a list scopes to one account's own keys (dashboard) or one
        key (the admin per-key filter)."""
        async with self._session_factory() as session:
            query = select(RequestLogModel).order_by(RequestLogModel.created_at.desc()).limit(
                limit
            )
            if virtual_keys is not None:
                query = query.where(RequestLogModel.virtual_key.in_(virtual_keys))
            rows = (await session.execute(query)).scalars().all()
            return [_request_log_entity(row) for row in rows]

    async def cache_stats(self, *, virtual_keys: list[str] | None) -> CacheStats:
        """Hit/miss counts from `request_log.cache` (docs/decisions.md
        ADR-025) — `cache_entries` has no row for a miss, so it can't answer
        this question on its own."""
        async with self._session_factory() as session:
            query = select(RequestLogModel.cache, func.count()).group_by(RequestLogModel.cache)
            if virtual_keys is not None:
                query = query.where(RequestLogModel.virtual_key.in_(virtual_keys))
            counts = dict((await session.execute(query)).all())

        label = virtual_keys[0] if virtual_keys is not None and len(virtual_keys) == 1 else None
        return CacheStats(
            virtual_key=label,
            hits=int(counts.get("hit", 0)),
            misses=int(counts.get("miss", 0)),
        )


def _cache_entry_domain(row: CacheEntryModel) -> CacheEntry:
    return CacheEntry(
        virtual_key=row.virtual_key,
        alias=row.alias,
        prompt_text=row.prompt_text,
        embedding=tuple(row.embedding),
        response_body=row.response_body,
        hit_count=row.hit_count,
        entry_id=row.id,
        created_at=row.created_at,
    )


class PostgresCacheRepository:
    """The `CachePort` implementation (docs/decisions.md ADR-020/ADR-021):
    a plain per-`(virtual_key, alias)` fetch plus in-process cosine
    similarity (`CacheDecisionService`, application layer) rather than a
    `pgvector` index — see ADR-020 for why that's adequate at this cache's
    scale, and the documented upgrade path if it ever isn't.

    `store`/`record_hit` never raise, matching `AccountingPort`'s "adapter
    owns its own I/O failures" contract (ADR-016) — a cache write is
    non-critical bookkeeping on a request that already has a real answer."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]):
        self._session_factory = session_factory

    async def candidates(self, *, virtual_key: str, alias: str) -> list[CacheEntry]:
        async with self._session_factory() as session:
            result = await session.execute(
                select(CacheEntryModel).where(
                    CacheEntryModel.virtual_key == virtual_key,
                    CacheEntryModel.alias == alias,
                )
            )
            return [_cache_entry_domain(row) for row in result.scalars().all()]

    async def store(
        self,
        *,
        virtual_key: str,
        alias: str,
        prompt_text: str,
        embedding: tuple[float, ...],
        response_body: dict[str, Any],
    ) -> None:
        try:
            async with self._session_factory() as session:
                session.add(
                    CacheEntryModel(
                        virtual_key=virtual_key,
                        alias=alias,
                        prompt_text=prompt_text,
                        embedding=list(embedding),
                        response_body=response_body,
                    )
                )
                await session.commit()
        except Exception:
            logger.exception(
                "cache_write_failed virtual_key=%s alias=%s", virtual_key, alias
            )
            CACHE_WRITE_FAILURES_TOTAL.labels(path="store").inc()

    async def record_hit(self, entry_id: int) -> None:
        try:
            async with self._session_factory() as session:
                await session.execute(
                    text("UPDATE cache_entries SET hit_count = hit_count + 1 WHERE id = :id"),
                    {"id": entry_id},
                )
                await session.commit()
        except Exception:
            logger.exception("cache_hit_count_update_failed entry_id=%s", entry_id)
            CACHE_WRITE_FAILURES_TOTAL.labels(path="record_hit").inc()
