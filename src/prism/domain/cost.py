"""Cost computation — pure domain logic, deliberately isolated so it can be
unit tested without a database, HTTP client, or running server (see
docs/decisions.md ADR-007 and PRISM_PROBLEM_STATEMENT.md's Must Have #9:
"Provide automated tests for critical logic such as cost computation").

Must always be computed from provider-reported usage, never client-declared
token counts (PRISM_PROBLEM_STATEMENT.md §Avoid These Mistakes).
"""

from __future__ import annotations

from prism.domain.entities import ModelPrice
from prism.domain.value_objects import Cost, Usage

_TOKENS_PER_MILLION = 1_000_000


def compute_cost(usage: Usage, price: ModelPrice) -> Cost:
    input_cost = (usage.prompt_tokens / _TOKENS_PER_MILLION) * price.input_per_1m
    output_cost = (usage.completion_tokens / _TOKENS_PER_MILLION) * price.output_per_1m
    return Cost(usd=input_cost + output_cost)
