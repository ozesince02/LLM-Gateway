"""Provider-for-model resolution (docs/decisions.md ADR-010): a model name
resolves to whichever configured provider's name it's uniquely prefixed
with, and fails loudly at config time if that's ambiguous or absent."""

from __future__ import annotations

import pytest

from prism.domain.entities import ModelAlias, Provider
from prism.domain.errors import ConfigError, UnknownModelError
from prism.domain.gateway_config import GatewayConfig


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
