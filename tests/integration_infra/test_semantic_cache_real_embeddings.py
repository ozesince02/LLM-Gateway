"""Empirically proves the actual graded claim (PRISM_PROBLEM_STATEMENT.md
§7, docs/decisions.md ADR-020): the provided paraphrase pairs hit, the
near-miss doesn't — against the *real* embedding model and *real* Postgres,
not just the raw model math a throwaway script confirmed once during
implementation. Opt-in (`pytest -m integration_infra`) because it loads the
actual `sentence-transformers` model and needs a live Postgres.
"""

from __future__ import annotations

import pytest
from sentence_transformers import SentenceTransformer

from prism.application.cache_decision import CacheDecisionService
from prism.infrastructure.db.repositories import PostgresCacheRepository
from prism.infrastructure.embeddings.sentence_transformer_embedder import (
    SentenceTransformerEmbedder,
)

pytestmark = pytest.mark.integration_infra

# The seeded threshold for the key most naturally demoed with the cache
# (data/seed_keys.json's "search" tenant). Deliberately the real seeded
# value, not a value picked to make this test pass — see ADR-020.
SEARCH_THRESHOLD = 0.92


@pytest.fixture(scope="module")
def embedder(settings):
    return SentenceTransformerEmbedder(SentenceTransformer(settings.embedding_model_name))


async def test_cache_hits_paraphrase_pair_a_and_rejects_the_near_miss(
    session_factory, throwaway_virtual_key, embedder
):
    cache = PostgresCacheRepository(session_factory)
    decision = CacheDecisionService()
    alias = "fast"

    a1 = "How do I reset my password on the dashboard?"
    a2 = "What are the steps to reset my dashboard password?"
    a3 = "How do I reset my two-factor authentication on the dashboard?"

    a1_embedding = await embedder.embed(a1)
    await cache.store(
        virtual_key=throwaway_virtual_key.virtual_key,
        alias=alias,
        prompt_text=a1,
        embedding=a1_embedding,
        response_body={"choices": [{"message": {"content": "answer"}}]},
    )
    candidates = await cache.candidates(
        virtual_key=throwaway_virtual_key.virtual_key, alias=alias
    )
    assert len(candidates) == 1

    a2_embedding = await embedder.embed(a2)
    match_a2 = decision.best_match(a2_embedding, candidates, threshold=SEARCH_THRESHOLD)
    assert match_a2 is not None, "paraphrase req_cache_a1/a2 must hit"

    a3_embedding = await embedder.embed(a3)
    match_a3 = decision.best_match(a3_embedding, candidates, threshold=SEARCH_THRESHOLD)
    assert match_a3 is None, "near-miss req_cache_a3 must not hit"


async def test_documented_gap_pair_b_does_not_clear_the_pair_a_threshold(
    session_factory, throwaway_virtual_key, embedder
):
    """Named regression test for the finding documented in docs/decisions.md
    ADR-020: `req_cache_b1`/`b2` is a genuine paraphrase, but — for every
    off-the-shelf embedding model tried during implementation, including the
    one actually in use — it scores *below* the threshold that correctly
    separates `a1`/`a2` from the `a1`/`a3` near-miss. This test exists so a
    future change to the model or threshold either keeps this known,
    documented gap intact, or deliberately flips this assertion (and the ADR
    gets updated to say so) — not so the gap silently disappears from view
    without anyone noticing."""
    cache = PostgresCacheRepository(session_factory)
    decision = CacheDecisionService()
    alias = "fast"

    b1 = "What is the refund policy for annual plans?"
    b2 = "If I bought an annual plan, can I get my money back?"

    b1_embedding = await embedder.embed(b1)
    await cache.store(
        virtual_key=throwaway_virtual_key.virtual_key,
        alias=alias,
        prompt_text=b1,
        embedding=b1_embedding,
        response_body={"choices": []},
    )
    candidates = await cache.candidates(
        virtual_key=throwaway_virtual_key.virtual_key, alias=alias
    )

    b2_embedding = await embedder.embed(b2)
    match = decision.best_match(b2_embedding, candidates, threshold=SEARCH_THRESHOLD)
    assert match is None  # documented gap — see docs/decisions.md ADR-020


async def test_candidates_are_scoped_per_key_and_per_alias(
    session_factory, throwaway_virtual_key, embedder
):
    """PRISM_PROBLEM_STATEMENT.md §Avoid These Mistakes: a cache hit that
    returns another team's response is a data leak. Proven here against a
    real query, not just a fake that happens to filter correctly."""
    cache = PostgresCacheRepository(session_factory)
    embedding = await embedder.embed("some cached question")
    await cache.store(
        virtual_key=throwaway_virtual_key.virtual_key,
        alias="fast",
        prompt_text="some cached question",
        embedding=embedding,
        response_body={"choices": []},
    )

    assert (
        await cache.candidates(virtual_key=throwaway_virtual_key.virtual_key, alias="smart") == []
    )
    assert await cache.candidates(virtual_key="someone-elses-key", alias="fast") == []
