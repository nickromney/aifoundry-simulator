"""Query-string values shared by the list routes."""

from __future__ import annotations


def parse_limit(raw: str, maximum: int, *, minimum: int = 1) -> int | None:
    """``raw`` as a whole number from ``minimum`` to ``maximum``, or None.

    Only ASCII decimal digits count: ``str.isdigit`` alone accepts a
    superscript two, which ``int`` then refuses. Leading zeros are allowed, and
    the digits after them are length-checked before ``int`` reads them, so an
    overlong value is refused instead of tripping Python's digit limit.
    """
    if not (raw.isascii() and raw.isdigit()):
        return None
    digits = raw.lstrip("0")
    if len(digits) > len(str(maximum)):
        return None
    value = int(digits or "0")
    return value if minimum <= value <= maximum else None
