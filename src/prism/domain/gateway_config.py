"""The gateway's loaded configuration: providers, model aliases, and prices.

This is an in-memory aggregate built once at startup by
`prism.config.seed_data` loaders (the infrastructure edge that reads JSON) and
handed to the application layer as plain, already-validated domain objects.

Provider-for-model resolution (docs/decisions.md ADR-010): a model alias's
`primary`/`fallbacks` entries are bare model name strings (e.g. "alpha-small"),
not (provider, model) pairs — docs/DATA_MODEL.md's sample config doesn't pair
them explicitly. Rather than assume a fixed naming convention (e.g. "split on
the last hyphen"), we resolve a model name to *whichever configured provider's
name it is prefixed with*, and fail loudly at load time if that's ambiguous or
absent — self-consistent with whatever providers happen to be configured,
not a hardcoded assumption about string shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from prism.domain.entities import AutoRouteConfig, ModelAlias, ModelPrice, Provider, RetryPolicy
from prism.domain.errors import ConfigError, UnknownModelError

# Falls back to gateway_config.sample.json's own numbers if a config file
# omits the "retry" block entirely, rather than failing startup over a
# genuinely optional section.
DEFAULT_RETRY_POLICY = RetryPolicy(max_attempts=3, initial_backoff_ms=200, backoff_multiplier=2)


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    providers: dict[str, Provider]
    model_aliases: dict[str, ModelAlias]
    model_prices: dict[str, ModelPrice]
    auto_route: AutoRouteConfig | None = field(default=None)
    retry_policy: RetryPolicy = field(default=DEFAULT_RETRY_POLICY)

    def resolve_alias(self, alias_or_model: str) -> ModelAlias:
        """Resolve a caller-supplied `model` field to a configured alias.

        Callers must use an alias (`fast`, `smart`) or `auto` — never a raw
        provider model name (PRISM_PROBLEM_STATEMENT.md §Avoid These
        Mistakes: "Do not let callers hardcode provider model names").
        `auto` itself is not resolvable here yet (see docs/roadmap.md
        Milestone 4) and is treated as unknown until then.
        """
        alias = self.model_aliases.get(alias_or_model)
        if alias is None:
            raise UnknownModelError(alias_or_model)
        return alias

    def provider_for_model(self, model_name: str) -> Provider:
        matches = [p for p in self.providers.values() if model_name.startswith(f"{p.name}-")]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ConfigError(
                f"Model {model_name!r} does not match any configured provider's name prefix"
            )
        raise ConfigError(
            f"Model {model_name!r} matches multiple providers: "
            f"{[p.name for p in matches]} — provider names must be unambiguous prefixes"
        )

    def price_for_model(self, model_name: str) -> ModelPrice:
        price = self.model_prices.get(model_name)
        if price is None:
            raise ConfigError(f"No price entry for model {model_name!r} in model_pricing.json")
        return price
