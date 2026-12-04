"""Fixed-point INR money: stored as integer units of 1/10_000 (4 decimal places)."""
from __future__ import annotations

import re

from .errors import LedgerError

UNIT = 10_000
_PATTERN = re.compile(r"^\d+(?:\.\d{1,4})?$")


def parse_money(value) -> int:
    raw = str(value).strip()
    if not _PATTERN.match(raw):
        raise LedgerError("VALIDATION", "Amount must be a positive INR decimal with at most 4 fractional digits")
    whole, _, fraction = raw.partition(".")
    amount = int(whole) * UNIT + int(fraction.ljust(4, "0") or 0)
    if amount <= 0:
        raise LedgerError("VALIDATION", "Amount must be greater than zero")
    return amount


def format_money(amount: int) -> str:
    sign = "-" if amount < 0 else ""
    absolute = abs(amount)
    whole, frac = divmod(absolute, UNIT)
    frac_s = str(frac).rjust(4, "0").rstrip("0")
    return f"{sign}{whole}{'.' + frac_s if frac_s else ''}"


def display_money(amount: int) -> str:
    """Human format with thousands separators and 2dp minimum, e.g. ₹1,84,250.00 style (western grouping)."""
    sign = "-" if amount < 0 else ""
    absolute = abs(amount)
    whole, frac = divmod(absolute, UNIT)
    frac_s = str(frac).rjust(4, "0").rstrip("0").ljust(2, "0")
    return f"{sign}₹{whole:,}.{frac_s}"
