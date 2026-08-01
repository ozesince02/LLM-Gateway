"""Pure math for the semantic cache and the `auto` router's classifier — no
I/O, no framework, nothing but arithmetic on embedding vectors, so it is
directly unit-testable without a real model or a database
(PRISM_PROBLEM_STATEMENT.md §Technical Requirements).

`math.fsum`/`**0.5` rather than numpy: these vectors are short and this runs
on a per-key candidate set that's small by construction (ADR-020) — numpy
would be a dependency this pure function doesn't need.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from prism.domain.value_objects import SimilarityScore


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> SimilarityScore:
    """Cosine similarity between two equal-length embedding vectors. A
    zero-magnitude vector (degenerate, shouldn't happen for a real sentence
    embedding) has undefined cosine similarity by definition — treated here
    as similarity 0 (no match) rather than raising, since a cache lookup or
    routing decision has a well-defined "no match" fallback either way."""
    if len(a) != len(b):
        raise ValueError(f"embedding dimension mismatch: {len(a)} != {len(b)}")

    dot = math.fsum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(math.fsum(x * x for x in a))
    norm_b = math.sqrt(math.fsum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return SimilarityScore(0.0)

    # Clamp: floating-point error can push an otherwise-valid result a hair
    # outside [-1, 1] (e.g. 1.0000000000000002), which SimilarityScore's own
    # validation would otherwise reject.
    value = max(-1.0, min(1.0, dot / (norm_a * norm_b)))
    return SimilarityScore(value)


def last_user_message(messages: list[dict[str, Any]]) -> str:
    """The text representation used for both the semantic cache's key scope
    and the `auto` router's classification input (ADR-021): the most recent
    `"role": "user"` message's content.

    Deliberately the *last* user message, not the full conversation — the
    documented tradeoff (see ADR-021) is that two conversations sharing the
    same last message but different prior context could theoretically share
    a cache entry.

    Empty string if no user message exists — defensive: the API schema
    already requires at least one message, but this stays correct even if
    that constraint ever loosens."""
    for message in reversed(messages):
        if message.get("role") == "user":
            return str(message.get("content", ""))
    return ""
