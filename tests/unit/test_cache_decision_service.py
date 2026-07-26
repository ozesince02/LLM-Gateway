"""`CacheDecisionService` against fake `CacheEntry` candidate lists — no
Postgres, no embedding model (docs/decisions.md ADR-020). Per-key/per-alias
*scoping* is `CachePort.candidates`'s job (the SQL `WHERE` clause), not this
service's — these tests only cover the pure hit/miss/best-match decision
over whatever candidates it's handed.
"""

from __future__ import annotations

from prism.application.cache_decision import CacheDecisionService
from prism.domain.entities import CacheEntry


def _entry(embedding: tuple[float, ...], **overrides) -> CacheEntry:
    defaults = dict(
        virtual_key="key-1",
        alias="fast",
        prompt_text="a cached question",
        embedding=embedding,
        response_body={"choices": []},
        entry_id=1,
    )
    defaults.update(overrides)
    return CacheEntry(**defaults)


def test_best_match_returns_none_for_empty_candidates():
    service = CacheDecisionService()
    assert service.best_match((1.0, 0.0), [], threshold=0.8) is None


def test_best_match_returns_none_when_nothing_meets_threshold():
    service = CacheDecisionService()
    candidates = [_entry((0.0, 1.0))]  # orthogonal to the query -> similarity 0
    assert service.best_match((1.0, 0.0), candidates, threshold=0.8) is None


def test_best_match_returns_the_candidate_above_threshold():
    service = CacheDecisionService()
    candidate = _entry((1.0, 0.0), entry_id=42)
    assert service.best_match((1.0, 0.0), [candidate], threshold=0.9) is candidate


def test_best_match_picks_the_highest_scoring_candidate_among_several():
    service = CacheDecisionService()
    near_miss = _entry((0.9, 0.436), entry_id=1)  # ~0.9 similarity to (1,0)
    best = _entry((1.0, 0.0), entry_id=2)  # exact match
    also_above_threshold = _entry((0.95, 0.312), entry_id=3)

    match = service.best_match((1.0, 0.0), [near_miss, best, also_above_threshold], threshold=0.8)

    assert match is best


def test_best_match_respects_per_key_scoped_candidates_it_is_given():
    # This service trusts its `candidates` argument is already scoped
    # (CachePort.candidates's job) — passing an unscoped list that happens
    # to include another key's entry, it can still "match" it. The real
    # safety net is the SQL WHERE clause, exercised separately against
    # PostgresCacheRepository, not re-proven here.
    service = CacheDecisionService()
    other_keys_entry = _entry((1.0, 0.0), virtual_key="someone-elses-key")
    match = service.best_match((1.0, 0.0), [other_keys_entry], threshold=0.9)
    assert match is other_keys_entry
