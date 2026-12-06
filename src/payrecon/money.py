"""Money is kept in integer cents (kopiyky) to avoid float rounding."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

_SPACES = re.compile(r"[\s\u00a0\u202f']")
_NUMBER = re.compile(r"-?\d{1,15}(?:\.\d{1,6})?")


def parse_amount(text: str, decimal_sep: str = ".") -> int:
    """ "1 234,56" → 123456 with ``decimal_sep=","``; "(5.00)" and "-5.00" are negative."""
    raw = _SPACES.sub("", text.strip())
    negative = raw.startswith("(") and raw.endswith(")")
    raw = raw.strip("()")
    if decimal_sep == ",":
        raw = raw.replace(".", "").replace(",", ".")
    else:
        raw = raw.replace(",", "")
    if not _NUMBER.fullmatch(raw):
        raise ValueError(f"not an amount: {text!r}")
    cents = int((Decimal(raw) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return -cents if negative else cents


def format_amount(cents: int, currency: str) -> str:
    """123456 → "1 234,56 UAH" with non-breaking spaces."""
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(cents), 100)
    return f"{sign}{whole:,}".replace(",", "\u00a0") + f",{frac:02d}\u00a0{currency}"
