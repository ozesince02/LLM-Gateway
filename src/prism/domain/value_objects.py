"""Domain value objects: immutable, no identity, defined purely by their values.

Plain `dataclasses`, not Pydantic models — the domain layer must not depend on
any framework (see docs/decisions.md ADR-007). Parsing/validation of untrusted
input happens at the edges (config loaders, API schemas); by the time a value
object exists, it is assumed valid.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Usage:
    """Token counts as reported by an upstream provider — never client-declared."""

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int

    def __post_init__(self) -> None:
        if self.prompt_tokens < 0 or self.completion_tokens < 0:
            raise ValueError("token counts cannot be negative")


@dataclass(frozen=True, slots=True)
class Cost:
    """A computed cost in USD. Kept as a distinct type (not a bare float) so it is
    never confused with an arbitrary number and always carries its unit."""

    usd: float

    def __post_init__(self) -> None:
        if self.usd < 0:
            raise ValueError("cost cannot be negative")

    def formatted(self, decimals: int = 6) -> str:
        return f"{self.usd:.{decimals}f}"


@dataclass(frozen=True, slots=True)
class SimilarityScore:
    """A cosine similarity between two embedding vectors, always in [-1, 1]
    (in practice close to [0, 1] for sentence embeddings of natural-language
    text — see `domain/cache.py`). Kept as a distinct type, not a bare float,
    for the same reason `Cost` is: a similarity score and an arbitrary float
    should never be silently interchangeable, and callers comparing a score
    against a per-key `similarity_threshold` (docs/decisions.md ADR-021)
    should be comparing two values of the same declared meaning."""

    value: float

    def __post_init__(self) -> None:
        if not -1.0 - 1e-9 <= self.value <= 1.0 + 1e-9:
            raise ValueError(f"cosine similarity out of range: {self.value}")

    def meets(self, threshold: float) -> bool:
        return self.value >= threshold


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """Which provider/model actually served a request, and whether it was a
    fallback. Milestone 1 only ever produces is_fallback=False (no failover
    chain yet — see docs/roadmap.md Milestone 3)."""

    provider_name: str
    model: str
    is_fallback: bool = False

    @property
    def header_value(self) -> str:
        return f"{self.provider_name}/{self.model}"
