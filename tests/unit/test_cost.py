"""Cost computation must be exact and must never accept client-declared
tokens — see PRISM_PROBLEM_STATEMENT.md §Avoid These Mistakes and Must Have
#9. This is the test named explicitly in the problem statement."""

from __future__ import annotations

import pytest

from prism.domain.cost import compute_cost
from prism.domain.entities import ModelPrice
from prism.domain.value_objects import Usage


def test_compute_cost_matches_price_table():
    price = ModelPrice(model="alpha-small", input_per_1m=0.15, output_per_1m=0.60)
    usage = Usage(prompt_tokens=1_000_000, completion_tokens=500_000, total_tokens=1_500_000)

    cost = compute_cost(usage, price)

    assert cost.usd == pytest.approx(0.15 + 0.30)


def test_compute_cost_zero_tokens_is_zero_cost():
    price = ModelPrice(model="alpha-large", input_per_1m=3.00, output_per_1m=15.00)
    usage = Usage(prompt_tokens=0, completion_tokens=0, total_tokens=0)

    assert compute_cost(usage, price).usd == 0.0


def test_compute_cost_small_token_counts_are_proportional():
    price = ModelPrice(model="beta-small", input_per_1m=0.10, output_per_1m=0.40)
    usage = Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)

    cost = compute_cost(usage, price)

    expected = (10 / 1_000_000) * 0.10 + (5 / 1_000_000) * 0.40
    assert cost.usd == pytest.approx(expected)


def test_usage_rejects_negative_token_counts():
    with pytest.raises(ValueError):
        Usage(prompt_tokens=-1, completion_tokens=0, total_tokens=0)


def test_cost_rejects_negative_amount():
    from prism.domain.value_objects import Cost

    with pytest.raises(ValueError):
        Cost(usd=-0.01)


def test_cost_formatted_uses_fixed_decimals():
    from prism.domain.value_objects import Cost

    assert Cost(usd=0.00004321).formatted() == "0.000043"
    assert Cost(usd=0).formatted() == "0.000000"
