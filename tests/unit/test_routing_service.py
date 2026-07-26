"""`RoutingService`'s nearest-neighbor classification against a small fixed
labeled example set and a deterministic fake embedding function — no real
model, no network (docs/decisions.md ADR-022). Real-model accuracy against
`data/routing_eval.jsonl` is a separate concern, covered by
`scripts/routing_eval.py`, not a unit test.
"""

from __future__ import annotations

import pytest

from prism.application.routing_service import RoutingExample, RoutingService
from prism.domain.entities import AutoRouteConfig

_AUTO_ROUTE = AutoRouteConfig(simple_tier="fast", complex_tier="smart")


class _FakeEmbeddingPort:
    """Embeds a prompt as a 2-D vector `(1, n)`, where `n` is however many
    times the literal substring "hard" appears — a deterministic,
    inspectable stand-in for "prompts about hard things cluster together"
    that needs no real model. Must be at least 2-D: cosine similarity is
    scale-invariant, so a 1-D vector can never distinguish magnitude (every
    positive scalar points the same direction) — the *direction* has to
    change with "hardness" for nearest-neighbor voting to mean anything."""

    def __init__(self):
        self.calls: list[str] = []

    async def embed(self, text: str) -> tuple[float, ...]:
        self.calls.append(text)
        return (1.0, float(text.lower().count("hard")))


def _examples() -> list[RoutingExample]:
    return [
        RoutingExample(prompt="what is 2+2", tier="simple", embedding=(1.0, 0.0)),
        RoutingExample(prompt="translate hello", tier="simple", embedding=(1.0, 0.0)),
        RoutingExample(prompt="capital of france", tier="simple", embedding=(1.0, 0.0)),
        RoutingExample(prompt="a hard proof", tier="complex", embedding=(1.0, 1.0)),
        RoutingExample(prompt="a hard hard problem", tier="complex", embedding=(1.0, 2.0)),
        RoutingExample(prompt="hard hard hard reasoning", tier="complex", embedding=(1.0, 3.0)),
    ]


async def test_classify_picks_the_majority_tier_among_nearest_neighbors():
    service = RoutingService(_examples(), _AUTO_ROUTE, _FakeEmbeddingPort(), k=3)

    decision = await service.classify("what is the capital of spain")  # embeds to (1.0, 0.0)

    assert decision.alias == "fast"  # simple_tier
    assert "simple" in decision.reason


async def test_classify_picks_complex_when_nearest_neighbors_are_complex():
    service = RoutingService(_examples(), _AUTO_ROUTE, _FakeEmbeddingPort(), k=3)

    decision = await service.classify("this is a hard hard question")  # embeds to (1.0, 2.0)

    assert decision.alias == "smart"  # complex_tier
    assert "complex" in decision.reason


async def test_classify_reason_names_the_top_match_and_its_score():
    service = RoutingService(_examples(), _AUTO_ROUTE, _FakeEmbeddingPort(), k=3)

    decision = await service.classify("what is 2+2")  # exact embedding match, sim=1.0

    assert "sim=1.000" in decision.reason


async def test_classify_uses_embedding_port_exactly_once_per_call():
    embedder = _FakeEmbeddingPort()
    service = RoutingService(_examples(), _AUTO_ROUTE, embedder, k=3)

    await service.classify("what is 2+2")

    assert embedder.calls == ["what is 2+2"]


def test_routing_service_rejects_an_empty_example_set():
    with pytest.raises(ValueError, match="at least one"):
        RoutingService([], _AUTO_ROUTE, _FakeEmbeddingPort())


def test_routing_service_rejects_non_positive_k():
    # Guards the clamp math itself: min(k, len(examples)) with k <= 0 could
    # otherwise clamp-then-decrement into a negative _k.
    with pytest.raises(ValueError, match="k must be"):
        RoutingService(_examples(), _AUTO_ROUTE, _FakeEmbeddingPort(), k=0)


async def test_routing_service_clamps_k_to_the_available_example_count():
    # k=100 against 6 examples shouldn't crash or misbehave — it should just
    # vote over the 5 nearest (clamped to 6, then down to the nearest odd
    # value — see test_routing_service_keeps_clamped_k_odd below for why 6
    # specifically would be the wrong clamp) rather than index past the
    # sorted candidate list.
    service = RoutingService(_examples(), _AUTO_ROUTE, _FakeEmbeddingPort(), k=100)
    decision = await service.classify("what is 2+2")
    assert decision.alias == "fast"


async def test_routing_service_keeps_clamped_k_odd_to_avoid_ties():
    # 6 examples (3 simple, 3 complex) is an even count. A naive
    # min(k, len(examples)) clamp with k=6 would vote over all 6 -> an
    # exact 3-3 tie, silently resolved by the undocumented "ties favor
    # simple" fallback rather than the documented "odd k can't tie"
    # guarantee. Clamping down to the nearest odd value (5) keeps that
    # guarantee true instead of merely usually true.
    service = RoutingService(_examples(), _AUTO_ROUTE, _FakeEmbeddingPort(), k=6)
    assert service._k == 5  # asserting the clamp itself, not just its downstream effect

    decision = await service.classify("what is 2+2")
    assert decision.alias == "fast"
