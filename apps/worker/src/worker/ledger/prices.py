"""Model prices per token. A model without a price raises instead of costing zero."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from contracts._types import ContractModel
from pydantic import Field, TypeAdapter

from worker.ledger.money import ceil_div

PRICES_PATH = Path(__file__).with_name("prices.json")
_RATE_SCALE = 1_000_000
# Strict, so a float or a numeric string in a price file is an error.
_Rate = Annotated[int, Field(strict=True, ge=0)]


class UnknownModelPriceError(Exception):
    """Raised when a model has no price, so its cost cannot be bounded."""


class ModelPrice(ContractModel):
    """Micro-dollars per token, times 1e6: $3 per million tokens is 3,000,000."""

    input_micros_per_token_x1e6: _Rate
    output_micros_per_token_x1e6: _Rate


_PRICES = TypeAdapter(dict[str, ModelPrice])


@lru_cache(maxsize=8)
def load_prices(overrides_path: str | None) -> dict[str, ModelPrice]:
    """Return the bundled prices with an optional JSON file laid over them.

    Files are read once per process.
    """
    prices = _PRICES.validate_json(PRICES_PATH.read_bytes())
    if overrides_path is not None:
        prices |= _PRICES.validate_json(Path(overrides_path).read_bytes())
    return prices


def cost_micros(model: str, in_tokens: int, out_tokens: int) -> int:
    """Return the cost of a call in micro-dollars, rounded up."""
    if in_tokens < 0 or out_tokens < 0:
        raise ValueError("token counts must not be negative")
    price = load_prices(os.getenv("ACP_PRICE_OVERRIDES") or None).get(model)
    if price is None:
        raise UnknownModelPriceError(f"no price for model {model!r}")
    total = (
        in_tokens * price.input_micros_per_token_x1e6
        + out_tokens * price.output_micros_per_token_x1e6
    )
    return ceil_div(total, _RATE_SCALE)
