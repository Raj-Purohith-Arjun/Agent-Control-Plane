"""Money conversion, model prices, and the script that updates them (ADR 0008)."""

import importlib.util
import json
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError
from worker.ledger import UnknownModelPriceError, cost_micros, usd_to_micros
from worker.ledger.prices import PRICES_PATH, load_prices

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "update_prices.py"
# Three models in LiteLLM's format. The numbers are made up.
UPSTREAM = """{
  "big-model": {"litellm_provider": "anthropic", "mode": "chat",
    "input_cost_per_token": 3e-06, "output_cost_per_token": 1.5e-05},
  "gemini/small-model": {"litellm_provider": "gemini", "mode": "chat",
    "input_cost_per_token": 7.5e-08, "output_cost_per_token": 3e-07},
  "odd-model": {"litellm_provider": "openai", "mode": "responses",
    "input_cost_per_token": 1.00000000000001e-06, "output_cost_per_token": 2e-06}
}"""


def _price(input_rate: Any, output_rate: Any) -> dict[str, Any]:
    return {
        "input_micros_per_token_x1e6": input_rate,
        "output_micros_per_token_x1e6": output_rate,
    }


def _override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str) -> None:
    path = tmp_path / "overrides.json"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setenv("ACP_PRICE_OVERRIDES", str(path))


@pytest.fixture(autouse=True)
def _no_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACP_PRICE_OVERRIDES", raising=False)


@pytest.fixture
def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("update_prices", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("usd", "micros"),
    [
        ("1", 1_000_000),
        ("0.000001", 1),
        ("0.0000010000001", 2),
        ("0.0000000001", 1),
        ("0", 0),
        ("19.99", 19_990_000),
    ],
)
def test_usd_to_micros_rounds_up(usd: str, micros: int) -> None:
    assert usd_to_micros(Decimal(usd)) == micros


def test_usd_to_micros_rounds_up_beyond_the_default_decimal_precision() -> None:
    assert usd_to_micros(Decimal("123456789.0000000000000000000000000001")) == (
        123_456_789_000_001
    )


@pytest.mark.parametrize("bad", [0.1, 1, "1", Decimal(-1), Decimal("NaN")])
def test_usd_to_micros_takes_only_non_negative_decimals(bad: Any) -> None:
    with pytest.raises((TypeError, ValueError)):
        usd_to_micros(bad)


def test_cost_is_exact_and_rounds_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prices = {"m": _price(75_000, 300_000)}  # $0.075 and $0.30 per million tokens.
    _override(tmp_path, monkeypatch, json.dumps(prices))
    assert cost_micros("m", 1_000_000, 1_000_000) == 75_000 + 300_000
    assert cost_micros("m", 1, 0) == 1
    assert cost_micros("m", 40, 10) == 6
    assert cost_micros("m", 41, 10) == 7
    assert cost_micros("m", 0, 0) == 0


def test_model_without_a_price_raises() -> None:
    with pytest.raises(UnknownModelPriceError, match="no-such-model"):
        cost_micros("no-such-model", 1, 1)


def test_negative_token_counts_are_rejected() -> None:
    model = next(iter(load_prices(None)))
    for tokens in ((-1, 0), (0, -1)):
        with pytest.raises(ValueError, match="negative"):
            cost_micros(model, *tokens)


def test_override_adds_and_replaces_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    known, other = list(load_prices(None))[:2]
    before = cost_micros(other, 1_000, 1_000)
    prices = {"local-llama": _price(0, 0), known: _price(5_000_000, 0)}
    _override(tmp_path, monkeypatch, json.dumps(prices))
    assert cost_micros("local-llama", 1_000, 1_000) == 0
    assert cost_micros(known, 10, 10) == 50
    assert cost_micros(other, 1_000, 1_000) == before


@pytest.mark.parametrize(
    "content",
    [
        json.dumps({"m": _price(0.5, 1)}),
        json.dumps({"m": _price(-1, 1)}),
        json.dumps({"m": _price("1", 1)}),
        json.dumps({"m": {"input_micros_per_token_x1e6": 1}}),
        json.dumps({"m": _price(1, 1) | {"currency": "EUR"}}),
        "not json",
    ],
)
def test_malformed_override_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    _override(tmp_path, monkeypatch, content)
    with pytest.raises(ValidationError):
        cost_micros("m", 1, 1)


def test_missing_override_file_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACP_PRICE_OVERRIDES", str(tmp_path / "absent.json"))
    with pytest.raises(FileNotFoundError):
        cost_micros("m", 1, 1)


def test_bundled_prices_cover_the_default_model_and_name_their_source() -> None:
    prices = load_prices(None)
    assert "gemini-2.5-flash-lite" in prices
    # A zero rate would let a model spend without limit.
    assert all(
        price.input_micros_per_token_x1e6 > 0 and price.output_micros_per_token_x1e6 > 0
        for price in prices.values()
    )
    source = (PRICES_PATH.parent / "PRICES_SOURCE.md").read_text(encoding="utf-8")
    assert "MIT License" in source and "Copyright (c) 2023 Berri AI" in source


def test_script_compacts_upstream_prices_exactly(script: ModuleType) -> None:
    assert script.compact(UPSTREAM) == {
        "big-model": _price(3_000_000, 15_000_000),
        "odd-model": _price(1_000_001, 2_000_000),  # Finer than the unit: rounds up.
        "small-model": _price(75_000, 300_000),
    }


@pytest.mark.parametrize(
    "change",
    [
        {"input_cost_per_token": 0},
        {"output_cost_per_token": 0.0},
        {"mode": "embedding"},
        {"litellm_provider": "bedrock"},
    ],
)
def test_script_leaves_out_models_it_cannot_price(
    script: ModuleType, change: dict[str, Any]
) -> None:
    upstream = json.loads(UPSTREAM)
    upstream["big-model"] |= change
    assert "big-model" not in script.compact(json.dumps(upstream))
    del upstream["odd-model"]["output_cost_per_token"]
    assert "odd-model" not in script.compact(json.dumps(upstream))


@pytest.mark.parametrize("bare_name_first", [True, False])
def test_script_keeps_the_higher_price_of_a_model_listed_twice(
    script: ModuleType, bare_name_first: bool
) -> None:
    upstream = json.loads(UPSTREAM)
    prefixed = upstream["gemini/small-model"]
    entries = [
        ("small-model", prefixed | {"output_cost_per_token": 5e-07}),
        ("gemini/small-model", prefixed),
    ]
    listed = dict(entries if bare_name_first else reversed(entries))
    assert script.compact(json.dumps(listed)) == {
        "small-model": _price(75_000, 500_000)
    }


def test_script_output_loads_as_prices(script: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "prices.json"
    path.write_text(script.render(script.compact(UPSTREAM)), encoding="utf-8")
    assert load_prices(str(path))["small-model"].input_micros_per_token_x1e6 == 75_000
