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
import urllib.request
from dataclasses import dataclass
from email.message import Message
from typing import Any
from urllib.parse import urlsplit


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
    try:
        if urlsplit(url).scheme not in ("http", "https"):
            raise TransportError("only http and https URLs are supported")
        # Inside the try: a URL or header that cannot be written is a ValueError from either line.
        request = urllib.request.Request(url, data=content, headers=headers or {}, method=method)
        with _opener().open(request, timeout=timeout) as response:
            return HttpResponse(response.status, response.headers, response.read())
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise TransportError(str(exc) or type(exc).__name__) from exc
