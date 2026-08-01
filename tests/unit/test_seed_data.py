"""Loaders must parse the *actual* provided capstone pack data files, and must
preserve the seed key values and alias names exactly — the demo flow and
provided scripts reference them by literal value
(PRISM_PROBLEM_STATEMENT.md §Load the Provided Data)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prism.config.seed_data import load_all, load_gateway_config, load_model_prices, load_seed_keys
from prism.domain.errors import ConfigError

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"


def test_load_model_prices_from_real_data_file():
    prices = load_model_prices(DATA_DIR / "model_pricing.json")

    assert prices["alpha-small"].input_per_1m == 0.15
    assert prices["alpha-small"].output_per_1m == 0.60
    assert set(prices) == {"alpha-small", "alpha-large", "beta-small", "beta-large"}


def test_load_seed_keys_preserves_seed_values():
    keys = load_seed_keys(DATA_DIR / "seed_keys.json")

    assert "prism-sk-search-1a2b3c" in keys
    search = keys["prism-sk-search-1a2b3c"]
    assert search.team == "search"
    assert search.monthly_budget_usd == 50
    assert search.model_allowlist == ("fast",)
    assert search.semantic_cache.enabled is True

    budget_demo = keys["prism-sk-budget-demo-0j1k2l"]
    assert budget_demo.monthly_budget_usd == pytest.approx(0.00001)
    assert budget_demo.semantic_cache.enabled is False


def test_load_gateway_config_preserves_alias_names_and_providers():
    config = load_gateway_config(DATA_DIR / "gateway_config.sample.json")

    assert set(config.providers) == {"alpha", "beta"}
    assert config.model_aliases["fast"].primary == "alpha-small"
    assert config.model_aliases["fast"].fallbacks == ("beta-small",)
    assert config.model_aliases["smart"].primary == "alpha-large"
    assert config.auto_route is not None
    assert config.auto_route.simple_tier == "fast"
    assert config.auto_route.complex_tier == "smart"


def test_load_gateway_config_parses_the_real_retry_block():
    config = load_gateway_config(DATA_DIR / "gateway_config.sample.json")

    assert config.retry_policy.max_attempts == 3
    assert config.retry_policy.initial_backoff_ms == 200
    assert config.retry_policy.backoff_multiplier == 2


def test_load_gateway_config_defaults_retry_policy_when_block_absent(tmp_path):
    config_file = tmp_path / "gateway_config.json"
    config_file.write_text(
        json.dumps(
            {
                "providers": [{"name": "alpha", "base_url": "http://a/v1", "api_key": "k"}],
                "model_aliases": {"fast": {"primary": "alpha-small"}},
            }
        ),
        encoding="utf-8",
    )

    config = load_gateway_config(config_file)

    assert config.retry_policy.max_attempts == 3
    assert config.retry_policy.initial_backoff_ms == 200


def test_load_gateway_config_malformed_retry_block_raises_config_error(tmp_path):
    config_file = tmp_path / "gateway_config.json"
    config_file.write_text(
        json.dumps(
            {
                "providers": [{"name": "alpha", "base_url": "http://a/v1", "api_key": "k"}],
                "model_aliases": {"fast": {"primary": "alpha-small"}},
                "retry": {"max_attempts": 0, "initial_backoff_ms": 200, "backoff_multiplier": 2},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError):
        load_gateway_config(config_file)


def test_load_all_cross_validates_aliases_against_providers_and_prices():
    gateway_config, virtual_keys = load_all(
        model_pricing_path=DATA_DIR / "model_pricing.json",
        seed_keys_path=DATA_DIR / "seed_keys.json",
        gateway_config_path=DATA_DIR / "gateway_config.sample.json",
    )

    assert gateway_config.provider_for_model("alpha-small").name == "alpha"
    assert gateway_config.price_for_model("alpha-small").input_per_1m == 0.15
    assert len(virtual_keys) == 4


def test_load_model_prices_missing_file_raises_config_error(tmp_path):
    with pytest.raises(ConfigError):
        load_model_prices(tmp_path / "does_not_exist.json")


def test_load_model_prices_malformed_json_raises_config_error(tmp_path):
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_model_prices(bad_file)


def test_load_model_prices_missing_field_raises_config_error(tmp_path):
    bad_file = tmp_path / "prices.json"
    bad_file.write_text('{"alpha-small": {"input_per_1m": 0.1}}', encoding="utf-8")

    with pytest.raises(ConfigError):
        load_model_prices(bad_file)
