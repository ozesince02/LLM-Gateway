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

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from prism.domain.entities import CacheEntry, RequestLogEntry, VirtualKey
from prism.domain.value_objects import Cost, Usage
from prism.infrastructure.db.models import CacheEntryModel, RequestLogModel, VirtualKeyModel
from prism.observability.metrics import ACCOUNTING_WRITE_FAILURES_TOTAL, CACHE_WRITE_FAILURES_TOTAL

logger = logging.getLogger(__name__)


def current_period() -> str:
    """Calendar-month budget period, e.g. "2026-07". A new month is simply a
    new (virtual_key, period) row — "reset-on-read" per
    PRISM_PROBLEM_STATEMENT.md §Acceptable Simplifications, no cron/reset job
    required."""
    return datetime.now(UTC).strftime("%Y-%m")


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
