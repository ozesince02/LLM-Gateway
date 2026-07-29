"""Pydantic response models for the read-only admin/dashboard reporting
endpoints (docs/API_CONTRACT.md §4-6, docs/decisions.md ADR-025). Wire shapes
match the contract's documented examples exactly (`key`, `from`, `to`) even
though the domain/repository layer uses different field names (`virtual_key`,
`period_from`, `period_to`) — Pydantic lives here, at the edge, same
convention as `schemas/chat.py` (docs/decisions.md ADR-007).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from prism.domain.entities import CacheStats, RequestLogEntry, UsageSummary


class UsageSummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    virtual_key: str = Field(alias="key")
    period_from: str = Field(alias="from")
    period_to: str = Field(alias="to")
    requests: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    cache_hits: int

    @classmethod
    def from_domain(cls, summary: UsageSummary) -> UsageSummaryResponse:
        return cls(
            virtual_key=summary.virtual_key,
            period_from=summary.period_from,
            period_to=summary.period_to,
            requests=summary.requests,
            prompt_tokens=summary.prompt_tokens,
            completion_tokens=summary.completion_tokens,
            cost_usd=summary.cost_usd,
            cache_hits=summary.cache_hits,
        )


class RequestLogEntryResponse(BaseModel):
    request_id: str
    virtual_key: str
    requested_model: str
    resolved_provider: str | None
    resolved_model: str | None
    status: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    cache: str
    fallback: bool
    route_reason: str | None
    retries: int
    latency_ms: float
    created_at: str

    @classmethod
    def from_domain(cls, entry: RequestLogEntry) -> RequestLogEntryResponse:
        return cls(
            request_id=entry.request_id,
            virtual_key=entry.virtual_key,
            requested_model=entry.requested_model,
            resolved_provider=entry.resolved_provider,
            resolved_model=entry.resolved_model,
            status=entry.status,
            prompt_tokens=entry.prompt_tokens,
            completion_tokens=entry.completion_tokens,
            cost_usd=entry.cost_usd,
            cache=entry.cache,
            fallback=entry.fallback,
            route_reason=entry.route_reason,
            retries=entry.retries,
            latency_ms=entry.latency_ms,
            created_at=entry.created_at.isoformat(),
        )


class CacheStatsResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    virtual_key: str | None = Field(alias="key", default=None)
    hits: int
    misses: int
    hit_rate: float

    @classmethod
    def from_domain(cls, stats: CacheStats) -> CacheStatsResponse:
        return cls(
            virtual_key=stats.virtual_key,
            hits=stats.hits,
            misses=stats.misses,
            hit_rate=stats.hit_rate,
        )
