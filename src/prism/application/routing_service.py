"""The `auto` alias's classifier (docs/decisions.md ADR-022, resolving
ADR-004's deferred "auto router classification method"): embedding
similarity to a small, hand-authored labeled example set
(`data/routing_examples.jsonl`), not `data/routing_eval.jsonl` — that file's
labels are eval-only and must never influence the classifier itself
(docs/DATA_MODEL.md §Source Data Files).

Classification is a k-nearest-neighbor vote: embed the incoming prompt,
cosine-compare it against every labeled example (reusing
`domain.cache.cosine_similarity`, the same function the semantic cache
uses), and take the majority `simple`/`complex` label among the `k` closest
examples. `k` defaults to an odd number so a two-way vote can't tie — and
is *kept* odd even when clamped down to a small example set (see
`RoutingService.__init__`), since a naive `min(k, len(examples))` clamp can
silently reintroduce an even count and, with it, a tie.
"""

from __future__ import annotations

from dataclasses import dataclass

from prism.application.ports import EmbeddingPort
from prism.domain.cache import cosine_similarity
from prism.domain.entities import AutoRouteConfig


@dataclass(frozen=True, slots=True)
class RoutingExample:
    """One labeled example, already embedded once at startup
    (`config.seed_data.load_routing_examples` + `api.app`'s lifespan) — a
    classification request never re-embeds the example set."""

    prompt: str
    tier: str  # "simple" | "complex"
    embedding: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    alias: str  # a concrete, resolvable alias — e.g. "fast" / "smart"
    reason: str


class RoutingService:
    def __init__(
        self,
        examples: list[RoutingExample],
        auto_route: AutoRouteConfig,
        embedding_port: EmbeddingPort,
        *,
        k: int = 5,
    ):
        if not examples:
            raise ValueError("RoutingService requires at least one labeled example")
        if k < 1:
            raise ValueError("k must be >= 1")
        self._examples = examples
        self._auto_route = auto_route
        self._embedding_port = embedding_port
        # Clamp to the example count, then down to the nearest odd value —
        # `min(k, len(examples))` alone can turn an odd `k` into an even
        # effective one (e.g. k=5 against 4 examples), silently reopening
        # the tie a caller picking an odd `k` was trying to rule out.
        clamped = min(k, len(examples))
        self._k = clamped - 1 if clamped % 2 == 0 else clamped

    async def classify(self, prompt: str) -> RoutingDecision:
        query_embedding = await self._embedding_port.embed(prompt)
        scored = sorted(
            ((cosine_similarity(query_embedding, ex.embedding).value, ex) for ex in self._examples),
            key=lambda pair: pair[0],
            reverse=True,
        )
        top_k = scored[: self._k]

        votes = {"simple": 0, "complex": 0}
        for _, example in top_k:
            votes[example.tier] += 1
        tier = "complex" if votes["complex"] > votes["simple"] else "simple"
        alias = (
            self._auto_route.complex_tier if tier == "complex" else self._auto_route.simple_tier
        )

        best_score, best_example = top_k[0]
        reason = (
            f"auto: classified {tier} ({votes[tier]}/{len(top_k)} nearest neighbors; "
            f"top match {best_example.prompt[:60]!r} sim={best_score:.3f})"
        )
        return RoutingDecision(alias=alias, reason=reason)


__all__ = ["RoutingDecision", "RoutingExample", "RoutingService"]
