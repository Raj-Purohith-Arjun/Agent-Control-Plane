"""Money as whole micro-dollars: 1 USD = 1,000,000. No float reaches Redis."""

from decimal import Decimal

MICROS_PER_USD = 1_000_000


def ceil_div(numerator: int, denominator: int) -> int:
    """Divide integers exactly and round up."""
    return -(-numerator // denominator)


def usd_to_micros(usd: Decimal) -> int:
    """Convert dollars to micro-dollars, rounding up."""
    if not isinstance(usd, Decimal):
        raise TypeError(f"usd must be a Decimal, not {type(usd).__name__}")
    if not usd.is_finite() or usd < 0:
        raise ValueError("usd must be finite and not negative")
    # Integers, because Decimal arithmetic rounds to 28 digits.
    numerator, denominator = usd.as_integer_ratio()
    return ceil_div(numerator * MICROS_PER_USD, denominator)
