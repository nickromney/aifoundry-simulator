"""Per-deployment token and request rate limits.

Azure OpenAI gives every deployment a tokens-per-minute (TPM) quota and a
requests-per-minute (RPM) limit, and answers 429 with ``Retry-After`` once one
is spent. A deployment here may declare ``tokens_per_minute``,
``requests_per_minute`` or both; one that declares neither is never limited
and costs one attribute check per request.

The model is deliberately simple (docs/RATE-LIMITS.md, ADR 0004):

- one fixed 60-second window per deployment, opened by the first request after
  the previous window ended;
- a request is admitted while the window has a request left and at least one
  token left, and counts as one request when admitted;
- the tokens the answer reports in ``usage`` are charged after it is
  generated, so the request that crosses the token limit succeeds and the next
  one is refused. A semantic-cache hit is charged no tokens.

Azure instead estimates a request's tokens when it arrives and evaluates RPM
over shorter periods, so exact admission differs. What a client or a gateway
keys on is the same: 429, ``Retry-After``, and the ``x-ratelimit-*`` headers.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.config import Deployment

WINDOW_SECONDS = 60.0


@dataclass
class _Window:
    started: float
    requests: int = 0
    tokens: int = 0


@dataclass(frozen=True)
class Admission:
    """The limiter's answer for one request to a limited deployment."""

    allowed: bool
    # "tokens" or "requests" when refused.
    exceeded: str | None
    retry_after_seconds: int
    limit_tokens: int | None
    limit_requests: int | None
    remaining_tokens: int | None
    remaining_requests: int | None

    def headers(self) -> dict[str, str]:
        found = {
            "x-ratelimit-limit-requests": self.limit_requests,
            "x-ratelimit-remaining-requests": self.remaining_requests,
            "x-ratelimit-limit-tokens": self.limit_tokens,
            "x-ratelimit-remaining-tokens": self.remaining_tokens,
            # Seconds until the window reopens, as Azure documents these two.
            "x-ratelimit-reset-requests": None if self.limit_requests is None else self.retry_after_seconds,
            "x-ratelimit-reset-tokens": None if self.limit_tokens is None else self.retry_after_seconds,
        }
        return {name: str(value) for name, value in found.items() if value is not None}


def _remaining(limit: int | None, used: int) -> int | None:
    return None if limit is None else max(0, limit - used)


class RateLimiter:
    """Thread-safe process-local rate-limit windows, one per limited deployment."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._windows: dict[str, _Window] = {}
        # Replaceable so a test can move time instead of sleeping through a window.
        self.clock: Callable[[], float] = time.monotonic

    def _window(self, name: str, now: float) -> _Window:
        window = self._windows.get(name)
        if window is None or now - window.started >= WINDOW_SECONDS:
            window = self._windows[name] = _Window(started=now)
        return window

    def _admission(self, deployment: Deployment, window: _Window, now: float, exceeded: str | None) -> Admission:
        return Admission(
            allowed=exceeded is None,
            exceeded=exceeded,
            retry_after_seconds=max(1, math.ceil(WINDOW_SECONDS - (now - window.started))),
            limit_tokens=deployment.tokens_per_minute,
            limit_requests=deployment.requests_per_minute,
            remaining_tokens=_remaining(deployment.tokens_per_minute, window.tokens),
            remaining_requests=_remaining(deployment.requests_per_minute, window.requests),
        )

    def admit(self, deployment: Deployment) -> Admission | None:
        """Count one request against ``deployment``, or refuse it. None when it has no limits."""
        if deployment.tokens_per_minute is None and deployment.requests_per_minute is None:
            return None
        now = self.clock()
        with self._lock:
            window = self._window(deployment.name, now)
            exceeded = None
            if deployment.requests_per_minute is not None and window.requests >= deployment.requests_per_minute:
                exceeded = "requests"
            elif deployment.tokens_per_minute is not None and window.tokens >= deployment.tokens_per_minute:
                exceeded = "tokens"
            if exceeded is None:
                window.requests += 1
            return self._admission(deployment, window, now, exceeded)

    def charge(self, deployment: Deployment, tokens: int) -> Admission:
        """Add an admitted request's tokens to its window and report what is left."""
        now = self.clock()
        with self._lock:
            window = self._windows.get(deployment.name)
            if window is None:  # the window was dropped while the request ran; charge nothing
                window = _Window(started=now)
            window.tokens += max(0, tokens)
            return self._admission(deployment, window, now, None)

    def snapshot(self, deployments: dict[str, Deployment]) -> dict[str, Any]:
        """Limits and current use for every limited deployment."""
        now = self.clock()
        with self._lock:
            limited = {}
            for name, deployment in deployments.items():
                if deployment.tokens_per_minute is None and deployment.requests_per_minute is None:
                    continue
                window = self._windows.get(name)
                live = window is not None and now - window.started < WINDOW_SECONDS
                limited[name] = {
                    "tokens_per_minute": deployment.tokens_per_minute,
                    "requests_per_minute": deployment.requests_per_minute,
                    "tokens_used": window.tokens if window is not None and live else 0,
                    "requests_used": window.requests if window is not None and live else 0,
                    "window_resets_in_seconds": (
                        max(1, math.ceil(WINDOW_SECONDS - (now - window.started)))
                        if window is not None and live
                        else None
                    ),
                }
            return {"window_seconds": int(WINDOW_SECONDS), "deployments": limited}
