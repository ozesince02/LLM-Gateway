"""`domain.cache`'s pure functions — no I/O, no model, no database
(PRISM_PROBLEM_STATEMENT.md §Technical Requirements: "cache decision" must
be unit-testable without infrastructure)."""

from __future__ import annotations

import pytest

from prism.domain.cache import cosine_similarity, last_user_message


def test_cosine_similarity_identical_vectors_is_one():
    assert cosine_similarity((1.0, 2.0, 3.0), (1.0, 2.0, 3.0)).value == pytest.approx(1.0)


def test_cosine_similarity_orthogonal_vectors_is_zero():
    assert cosine_similarity((1.0, 0.0), (0.0, 1.0)).value == pytest.approx(0.0)


def test_cosine_similarity_opposite_vectors_is_negative_one():
    assert cosine_similarity((1.0, 0.0), (-1.0, 0.0)).value == pytest.approx(-1.0)


def test_cosine_similarity_scale_invariant():
    # Cosine similarity ignores magnitude — a vector and its own 10x scaled
    # copy point the same direction, so similarity is still 1.0.
    assert cosine_similarity((1.0, 2.0), (10.0, 20.0)).value == pytest.approx(1.0)


def test_cosine_similarity_zero_vector_is_zero_not_a_crash():
    # Undefined by the actual math (division by a zero norm) — treated as
    # "no match" rather than raising, since every caller has a well-defined
    # fallback for "similarity 0" already (domain/cache.py's docstring).
    assert cosine_similarity((0.0, 0.0), (1.0, 1.0)).value == 0.0


def test_cosine_similarity_rejects_mismatched_dimensions():
    with pytest.raises(ValueError, match="dimension mismatch"):
        cosine_similarity((1.0, 2.0), (1.0, 2.0, 3.0))


def test_cosine_similarity_result_never_exceeds_one_despite_float_error():
    # A vector against itself, many dimensions, is exactly where floating
    # point error would push the raw ratio a hair past 1.0 without the
    # clamp in domain/cache.py.
    vector = tuple(float(i) for i in range(1, 400))
    score = cosine_similarity(vector, vector)
    assert score.value <= 1.0


def test_last_user_message_returns_most_recent_user_content():
    messages = [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "an answer"},
        {"role": "user", "content": "follow-up question"},
    ]
    assert last_user_message(messages) == "follow-up question"


def test_last_user_message_ignores_system_and_assistant_messages():
    messages = [
        {"role": "system", "content": "you are a helpful assistant"},
        {"role": "user", "content": "the actual question"},
        {"role": "assistant", "content": "an answer nobody should match against"},
    ]
    assert last_user_message(messages) == "the actual question"


def test_last_user_message_empty_when_no_user_message_exists():
    assert last_user_message([{"role": "system", "content": "just a system prompt"}]) == ""
