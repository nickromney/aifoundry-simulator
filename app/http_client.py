"""The simulator's one outbound HTTP path, on the standard library alone.

Used for the two requests the package makes itself: the JWKS fetch in
``app.auth`` and the ``foundrysim`` CLI. It speaks http and https only and
never follows a redirect, so a configured URL is the only host contacted,
through the proxy the environment names when it names one (``http_proxy``,
``https_proxy``, ``no_proxy``); a 3xx, 4xx or 5xx comes back as a response
for the caller to judge.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.request
from dataclasses import dataclass
from email.message import Message
from typing import Any
from urllib.parse import urlsplit

_PIECE = 65536


class TransportError(Exception):
    """No response arrived: refused, timed out, malformed, or not an http(s) URL."""


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    headers: Message
    content: bytes

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


def _opener() -> urllib.request.OpenerDirector:
    # Built by hand rather than with build_opener: that adds file and ftp
    # handlers, follows redirects and raises on a 4xx or 5xx.
    opener = urllib.request.OpenerDirector()
    for handler in (urllib.request.ProxyHandler(), urllib.request.HTTPHandler(), urllib.request.HTTPSHandler()):
        opener.add_handler(handler)
    return opener


def send(
    method: str, url: str, *, headers: dict[str, str] | None = None, content: bytes | None = None, timeout: float
) -> HttpResponse:
    """The response, within ``timeout`` seconds in all; ``TransportError`` when none arrived in that time.

    The standard library's timeout is the wait for each piece, so a server
    sending a byte at a time, each inside it, is read for as long as it likes.
    The request therefore runs on a thread of its own, and the caller stops
    waiting when the time is up; the thread stops at its next piece.
    """
    deadline = time.monotonic() + timeout
    outcome: list[HttpResponse | TransportError] = []

    def run() -> None:
        try:
            outcome.append(_send(method, url, headers, content, timeout, deadline))
        except TransportError as failure:
            outcome.append(failure)

    worker = threading.Thread(target=run, name="foundry-http-client", daemon=True)
    worker.start()
    worker.join(timeout)
    if not outcome:
        raise TransportError("timed out")
    if isinstance(outcome[0], TransportError):
        raise outcome[0]
    return outcome[0]


def _send(
    method: str, url: str, headers: dict[str, str] | None, content: bytes | None, timeout: float, deadline: float
) -> HttpResponse:
    try:
        if urlsplit(url).scheme not in ("http", "https"):
            raise TransportError("only http and https URLs are supported")
        # Inside the try: a URL or header that cannot be written is a ValueError from either line.
        request = urllib.request.Request(url, data=content, headers=headers or {}, method=method)
        with _opener().open(request, timeout=timeout) as response:
            body = bytearray()
            # A piece at a time, so that a caller who has stopped waiting is not read for any longer.
            while piece := response.read1(_PIECE):
                body += piece
                if time.monotonic() > deadline:
                    raise TransportError("timed out")
            return HttpResponse(response.status, response.headers, bytes(body))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise TransportError(str(exc) or type(exc).__name__) from exc
