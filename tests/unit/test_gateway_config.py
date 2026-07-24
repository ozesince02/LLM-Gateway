"""Provider-for-model resolution (docs/decisions.md ADR-010): a model name
resolves to whichever configured provider's name it's uniquely prefixed
with, and fails loudly at config time if that's ambiguous or absent."""

from __future__ import annotations

import pytest

from prism.domain.entities import ModelAlias, Provider, RetryPolicy
from prism.domain.errors import ConfigError, UnknownModelError
from prism.domain.gateway_config import DEFAULT_RETRY_POLICY, GatewayConfig


def _config(**overrides) -> GatewayConfig:
    defaults = dict(
        providers={
            "alpha": Provider(name="alpha", base_url="http://alpha/v1", api_key="k1"),
            "beta": Provider(name="beta", base_url="http://beta/v1", api_key="k2"),
        },
        model_aliases={
            "fast": ModelAlias(alias="fast", primary="alpha-small", fallbacks=("beta-small",)),
        },
        model_prices={},
    )
    defaults.update(overrides)
    return GatewayConfig(**defaults)


def test_provider_for_model_resolves_unique_prefix():
    config = _config()
    assert config.provider_for_model("alpha-small").name == "alpha"
    assert config.provider_for_model("beta-small").name == "beta"


def test_provider_for_model_raises_when_no_provider_matches():
    config = _config()
    with pytest.raises(ConfigError):
        config.provider_for_model("gamma-small")


def test_provider_for_model_raises_when_ambiguous():
    providers = {
        "alpha": Provider(name="alpha", base_url="http://alpha/v1", api_key="k1"),
        "alpha-eu": Provider(name="alpha-eu", base_url="http://alpha-eu/v1", api_key="k3"),
    }
    config = _config(providers=providers)
    with pytest.raises(ConfigError):
        config.provider_for_model("alpha-eu-small")


def test_resolve_alias_known_alias():
    config = _config()
    assert config.resolve_alias("fast").primary == "alpha-small"


def test_resolve_alias_unknown_raises_unknown_model_error():
    config = _config()
    with pytest.raises(UnknownModelError):
        config.resolve_alias("no-such-alias")


def test_gateway_config_defaults_to_the_sample_configs_retry_policy():
    config = _config()
    assert config.retry_policy == DEFAULT_RETRY_POLICY


# --- Milestone 3: RetryPolicy.backoff_seconds (docs/decisions.md ADR-018) ---


def test_retry_policy_first_attempt_never_backs_off():
    policy = RetryPolicy(max_attempts=3, initial_backoff_ms=200, backoff_multiplier=2)
    assert policy.backoff_seconds(1) == 0.0


def test_retry_policy_backoff_grows_by_the_configured_multiplier():
    policy = RetryPolicy(max_attempts=4, initial_backoff_ms=200, backoff_multiplier=2)
    assert policy.backoff_seconds(2) == pytest.approx(0.2)
    assert policy.backoff_seconds(3) == pytest.approx(0.4)
    assert policy.backoff_seconds(4) == pytest.approx(0.8)


def test_retry_policy_rejects_max_attempts_below_one():
    # A chain-walk loop keyed on range(1, max_attempts + 1) silently skips
    # every candidate without ever calling the provider if this isn't
    # caught here — see docs/decisions.md ADR-018.
    with pytest.raises(ValueError, match="max_attempts"):
        RetryPolicy(max_attempts=0, initial_backoff_ms=200, backoff_multiplier=2)


def test_retry_policy_rejects_negative_backoff():
    with pytest.raises(ValueError, match="initial_backoff_ms"):
        RetryPolicy(max_attempts=3, initial_backoff_ms=-1, backoff_multiplier=2)


def test_retry_policy_rejects_non_positive_multiplier():
    with pytest.raises(ValueError, match="backoff_multiplier"):
        RetryPolicy(max_attempts=3, initial_backoff_ms=200, backoff_multiplier=0)
