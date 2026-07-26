"""Loaders that turn the provided capstone-pack JSON files into validated
domain objects.

This is the one place in the codebase allowed to know that the seed data is
JSON on disk — everything downstream (application, api) only ever sees
`prism.domain` objects. Every malformed-input path raises `ConfigError` with
a message naming the file and the field, so a broken config fails loudly at
startup rather than producing a confusing error deep in a request handler.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from prism.domain.entities import (
    AutoRouteConfig,
    ModelAlias,
    ModelPrice,
    Provider,
    RateLimit,
    RetryPolicy,
    SemanticCacheConfig,
    VirtualKey,
)
from prism.domain.errors import ConfigError
from prism.domain.gateway_config import DEFAULT_RETRY_POLICY, GatewayConfig

_META_KEYS = {"_comment"}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Config file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Config file {path} is not valid JSON: {exc}") from exc


def load_model_prices(path: Path) -> dict[str, ModelPrice]:
    raw = _read_json(path)
    prices: dict[str, ModelPrice] = {}
    for model, entry in raw.items():
        if model in _META_KEYS:
            continue
        try:
            prices[model] = ModelPrice(
                model=model,
                input_per_1m=float(entry["input_per_1m"]),
                output_per_1m=float(entry["output_per_1m"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"{path}: malformed price entry for {model!r}: {exc}") from exc
    if not prices:
        raise ConfigError(f"{path}: no model prices found")
    return prices


def load_seed_keys(path: Path) -> dict[str, VirtualKey]:
    raw = _read_json(path)
    tenants = raw.get("tenants")
    if not isinstance(tenants, list) or not tenants:
        raise ConfigError(f"{path}: expected a non-empty 'tenants' list")

    keys: dict[str, VirtualKey] = {}
    for entry in tenants:
        try:
            virtual_key = entry["virtual_key"]
            cache_raw = entry.get("semantic_cache", {})
            keys[virtual_key] = VirtualKey(
                virtual_key=virtual_key,
                team=entry["team"],
                monthly_budget_usd=float(entry["monthly_budget_usd"]),
                rate_limit=RateLimit(
                    requests_per_minute=int(entry["rate_limit"]["requests_per_minute"]),
                    tokens_per_minute=entry["rate_limit"].get("tokens_per_minute"),
                ),
                model_allowlist=tuple(entry["model_allowlist"]),
                semantic_cache=SemanticCacheConfig(
                    enabled=bool(cache_raw.get("enabled", False)),
                    similarity_threshold=cache_raw.get("similarity_threshold"),
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"{path}: malformed tenant entry {entry!r}: {exc}") from exc
    return keys


def load_gateway_config(path: Path) -> GatewayConfig:
    raw = _read_json(path)

    providers: dict[str, Provider] = {}
    for entry in raw.get("providers", []):
        try:
            providers[entry["name"]] = Provider(
                name=entry["name"], base_url=entry["base_url"], api_key=entry["api_key"]
            )
        except (KeyError, TypeError) as exc:
            raise ConfigError(f"{path}: malformed provider entry {entry!r}: {exc}") from exc
    if not providers:
        raise ConfigError(f"{path}: no providers configured")

    model_aliases: dict[str, ModelAlias] = {}
    auto_route: AutoRouteConfig | None = None
    for alias_name, entry in raw.get("model_aliases", {}).items():
        if not isinstance(entry, dict):
            continue
        if "primary" in entry:
            model_aliases[alias_name] = ModelAlias(
                alias=alias_name,
                primary=entry["primary"],
                fallbacks=tuple(entry.get("fallbacks", [])),
            )
        elif "route_by_difficulty" in entry:
            route = entry["route_by_difficulty"]
            try:
                auto_route = AutoRouteConfig(
                    simple_tier=route["simple"], complex_tier=route["complex"]
                )
            except (KeyError, TypeError) as exc:
                raise ConfigError(f"{path}: malformed auto route config: {exc}") from exc
        else:
            raise ConfigError(
                f"{path}: alias {alias_name!r} has neither 'primary' nor "
                "'route_by_difficulty' — unrecognized alias shape"
            )
    if not model_aliases:
        raise ConfigError(f"{path}: no resolvable model aliases configured")

    retry_raw = raw.get("retry")
    if retry_raw is None:
        retry_policy = DEFAULT_RETRY_POLICY
    else:
        try:
            # RetryPolicy.__post_init__ validates max_attempts/backoff itself
            # (domain/entities.py) — a bad value raises ValueError here,
            # caught below and turned into the same ConfigError as any other
            # malformed field, so the invariant isn't checked twice.
            retry_policy = RetryPolicy(
                max_attempts=int(retry_raw["max_attempts"]),
                initial_backoff_ms=int(retry_raw["initial_backoff_ms"]),
                backoff_multiplier=float(retry_raw["backoff_multiplier"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"{path}: malformed 'retry' block: {exc}") from exc

    return GatewayConfig(
        providers=providers,
        model_aliases=model_aliases,
        model_prices={},  # filled in by the caller via `with_prices`, see below
        auto_route=auto_route,
        retry_policy=retry_policy,
    )


def load_all(
    *, model_pricing_path: Path, seed_keys_path: Path, gateway_config_path: Path
) -> tuple[GatewayConfig, dict[str, VirtualKey]]:
    """Loads all three seed files and cross-validates them: every alias's
    primary/fallback model must resolve to both a configured provider and a
    price entry, failing startup loudly otherwise rather than 500-ing on the
    first request that hits a bad alias."""
    prices = load_model_prices(model_pricing_path)
    gateway_config = load_gateway_config(gateway_config_path)
    gateway_config = GatewayConfig(
        providers=gateway_config.providers,
        model_aliases=gateway_config.model_aliases,
        model_prices=prices,
        auto_route=gateway_config.auto_route,
        retry_policy=gateway_config.retry_policy,
    )
    virtual_keys = load_seed_keys(seed_keys_path)

    for alias in gateway_config.model_aliases.values():
        for model in (alias.primary, *alias.fallbacks):
            gateway_config.provider_for_model(model)  # raises ConfigError if unresolvable
            gateway_config.price_for_model(model)  # raises ConfigError if missing

    return gateway_config, virtual_keys


def load_routing_examples(path: Path) -> list[tuple[str, str]]:
    """Parses `data/routing_examples.jsonl`'s hand-authored `{"prompt":
    ..., "tier": "simple"|"complex"}` examples (docs/decisions.md ADR-022) —
    returns bare `(prompt, tier)` pairs; embedding them is `api.app`'s
    lifespan's job (needs the async `EmbeddingPort`, which this
    synchronous, I/O-only loader deliberately doesn't depend on).

    Never confuse this with `data/routing_eval.jsonl`: that file's labels
    are eval-only (docs/DATA_MODEL.md §Source Data Files) and this loader
    never reads it."""
    examples: list[tuple[str, str]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise ConfigError(f"Routing examples file not found: {path}") from exc

    for line_number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
            prompt = entry["prompt"]
            tier = entry["tier"]
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path}:{line_number}: not valid JSON: {exc}") from exc
        except (KeyError, TypeError) as exc:
            raise ConfigError(f"{path}:{line_number}: missing 'prompt'/'tier': {exc}") from exc
        if tier not in ("simple", "complex"):
            raise ConfigError(
                f"{path}:{line_number}: tier must be 'simple' or 'complex', got {tier!r}"
            )
        examples.append((prompt, tier))

    if not examples:
        raise ConfigError(f"{path}: no routing examples found")
    return examples
