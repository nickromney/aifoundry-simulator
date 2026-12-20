"""Reading a request's JSON body: the one parser every route uses."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from starlette.requests import Request

_READ = "foundry_json_body"
# Half a surrogate pair as UTF-8 would write it, which Python's parser reads from a body's bytes.
_HALF_PAIR = re.compile(rb"\xed[\xa0-\xbf]")


def _finite(digits: str) -> float:
    value = float(digits)
    if not math.isfinite(value):
        raise ValueError(f"{digits} is not a number JSON can hold.")
    return value


def parse(raw: bytes) -> Any:
    """``raw`` as JSON; ValueError for anything that could not be written back as JSON.

    Python's parser also takes NaN, Infinity, numbers too large for a float
    and half of a surrogate pair (an emoji cut in two). A reply or an error
    that repeated one could not be sent, so they are refused here.
    """
    try:
        found = json.loads(raw, parse_constant=_finite, parse_float=_finite)
        # Half a pair comes as an escape, as its own bytes, or in UTF-16 or UTF-32, where neither can be
        # seen in the bytes; only those bodies have a NUL. Any other body is not written out to find one.
        if b"\\u" in raw or b"\x00" in raw or (b"\xed" in raw and _HALF_PAIR.search(raw)):
            json.dumps(found, ensure_ascii=False).encode()
    except RecursionError as exc:
        raise ValueError("The body is nested too deeply.") from exc
    return found


async def read(request: Request) -> Any:
    """The request's body, parsed once however many times it is asked for."""
    if not hasattr(request.state, _READ):
        setattr(request.state, _READ, parse(await request.body()))
    return getattr(request.state, _READ)
