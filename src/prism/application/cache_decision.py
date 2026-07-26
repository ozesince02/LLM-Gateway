"""The semantic cache's hit/miss decision — pure, no I/O, no model inference,
deliberately separable from `CachePort`'s Postgres fetch
(docs/decisions.md ADR-020) so it is unit-testable with a handful of fake
`CacheEntry` objects (PRISM_PROBLEM_STATEMENT.md §Technical Requirements:
"Provide automated tests for critical flows... cache decision").
"""

from __future__ import annotations

from prism.domain.cache import cosine_similarity
from prism.domain.entities import CacheEntry


class CacheDecisionService:
    def best_match(
        self,
        query_embedding: tuple[float, ...],
        candidates: list[CacheEntry],
        threshold: float,
    ) -> CacheEntry | None:
        """The candidate with the highest cosine similarity to
        `query_embedding`, if that similarity is `>= threshold` — `None`
        otherwise (including when `candidates` is empty). Ties broken by
        candidate order (first one seen wins); with real embeddings an exact
        tie is vanishingly unlikely and not worth a documented tiebreak rule.

        `candidates` is trusted to already be scoped to the right
        `(virtual_key, alias)` — that scoping is `CachePort.candidates`'s
        job (the query itself), not re-checked here, so a caller who
        accidentally passes an unscoped list gets no extra safety net from
        this method specifically."""
        best: CacheEntry | None = None
        best_score = threshold - 1.0  # anything below threshold can't win
        for candidate in candidates:
            score = cosine_similarity(query_embedding, candidate.embedding)
            if score.meets(threshold) and score.value > best_score:
                best = candidate
                best_score = score.value
        return best


__all__ = ["CacheDecisionService"]
