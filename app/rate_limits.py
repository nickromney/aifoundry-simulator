"""Per-deployment token and request rate limits.

Azure OpenAI gives every deployment a tokens-per-minute (TPM) quota and a
requests-per-minute (RPM) limit, and answers 429 with ``Retry-After`` once one
is spent. A deployment here may declare ``tokens_per_minute``,
``requests_per_minute`` or both; one that declares neither is never limited
and costs one attribute check per request.

The model is deliberately simple (docs/RATE-LIMITS.md, ADR 0004):

- each limit has a fixed window per deployment, opened by the first request
  after the previous one ended: 60 seconds for tokens, and
  ``request_window_seconds`` (60 unless set) for requests;
- a request is admitted while its window has a request left and the token
  window has at least one token left, and counts as one request when admitted;
- the tokens the answer reports in ``usage`` are charged after it is
  generated, so the request that crosses the token limit succeeds and the next
  one is refused. A semantic-cache hit is charged no tokens.

Azure instead estimates a request's tokens when it arrives, so exact admission
differs. What a client or a gateway
keys on is the same: 429, ``Retry-After``, and the ``x-ratelimit-*`` headers.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from app.config import Deployment

WINDOW_SECONDS = 60


@dataclass
class _Window:
    started: float
    used: int = 0


def _resets_in(window: _Window, seconds: int, now: float) -> int:
    """Whole seconds until a window of this length ends, never below 1."""
    return max(1, math.ceil(seconds - (now - window.started)))


@dataclass(frozen=True)
class Admission:
    """The limiter's answer for one request to a limited deployment."""

    # "tokens" or "requests" when refused.
    exceeded: str | None
    # Requests are counted per window, which may be shorter than a minute.
    limit_requests: int | None
    remaining_requests: int | None
    reset_requests_seconds: int
    request_window_seconds: int
    limit_tokens: int | None
    remaining_tokens: int | None
    reset_tokens_seconds: int

    @property
    def allowed(self) -> bool:
        return self.exceeded is None

    @property
    def retry_after_seconds(self) -> int:
        """Seconds until the limit that refused the request reopens."""
        return self.reset_tokens_seconds if self.exceeded == "tokens" else self.reset_requests_seconds

    def headers(self) -> dict[str, str]:
        found: dict[str, int | None] = {}
        if self.limit_requests is not None:
            found["x-ratelimit-limit-requests"] = self.limit_requests
            found["x-ratelimit-remaining-requests"] = self.remaining_requests
            found["x-ratelimit-reset-requests"] = self.reset_requests_seconds
            found["x-ratelimit-renewalperiod-requests"] = self.request_window_seconds
        if self.limit_tokens is not None:
            found["x-ratelimit-limit-tokens"] = self.limit_tokens
            found["x-ratelimit-remaining-tokens"] = self.remaining_tokens
            found["x-ratelimit-reset-tokens"] = self.reset_tokens_seconds
            found["x-ratelimit-renewalperiod-tokens"] = WINDOW_SECONDS
        return {name: str(value) for name, value in found.items()}


def _remaining(limit: int | None, used: int) -> int | None:
    return None if limit is None else max(0, limit - used)


def _requests_per_window(deployment: Deployment) -> int | None:
    """``requests_per_minute`` as a count per request window. The config check makes it a whole number."""
    if deployment.requests_per_minute is None:
        return None
    return deployment.requests_per_minute * deployment.request_window_seconds // WINDOW_SECONDS


class RateLimiter:
    """Thread-safe process-local rate-limit windows, two per limited deployment."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[str, _Window] = {}
        self._tokens: dict[str, _Window] = {}
        # Replaceable so a test can move time instead of sleeping through a window.
        self.clock: Callable[[], float] = time.monotonic

    def _admission(self, deployment: Deployment, requests: _Window, tokens: _Window, now: float) -> Admission:
        limit = _requests_per_window(deployment)
        return Admission(
            exceeded=None,
            limit_requests=limit,
            remaining_requests=_remaining(limit, requests.used),
            reset_requests_seconds=_resets_in(requests, deployment.request_window_seconds, now),
            request_window_seconds=deployment.request_window_seconds,
            limit_tokens=deployment.tokens_per_minute,
            remaining_tokens=_remaining(deployment.tokens_per_minute, tokens.used),
            reset_tokens_seconds=_resets_in(tokens, WINDOW_SECONDS, now),
        )

    def admit(self, deployment: Deployment) -> Admission | None:
        """Count one request against ``deployment``, or refuse it. None when it has no limits."""
        if deployment.tokens_per_minute is None and deployment.requests_per_minute is None:
            return None
        now = self.clock()
        with self._lock:
            requests = _open(self._requests, deployment.name, deployment.request_window_seconds, now)
            tokens = _open(self._tokens, deployment.name, WINDOW_SECONDS, now)
            found = self._admission(deployment, requests, tokens, now)
            no_requests, no_tokens = found.remaining_requests == 0, found.remaining_tokens == 0
            if no_requests and no_tokens:
                # Both are spent: name the one that keeps the caller waiting longer.
                later = found.reset_tokens_seconds > found.reset_requests_seconds
                return replace(found, exceeded="tokens" if later else "requests")
            if no_requests:
                return replace(found, exceeded="requests")
            if no_tokens:
                return replace(found, exceeded="tokens")
            requests.used += 1
            return self._admission(deployment, requests, tokens, now)

    def charge(self, deployment: Deployment, tokens: int) -> Admission:
        """Add an admitted request's tokens to its window and report what is left."""
        now = self.clock()
        with self._lock:
            # A window dropped while the request ran is not brought back: charge nothing.
            # One that ended while it ran is reported as the fresh one the next request will find.
            requests = self._requests.get(deployment.name)
            if requests is None or now - requests.started >= deployment.request_window_seconds:
                requests = _Window(started=now)
            spent = self._tokens.get(deployment.name) or _Window(started=now)
            spent.used += max(0, tokens)
            return self._admission(deployment, requests, spent, now)

    def snapshot(self, deployments: dict[str, Deployment]) -> dict[str, Any]:
        """Limits and current use for every limited deployment."""
        now = self.clock()
        with self._lock:
            limited = {}
            for name, deployment in deployments.items():
                if deployment.tokens_per_minute is None and deployment.requests_per_minute is None:
                    continue
                tokens_used, tokens_reset = _use(self._tokens.get(name), WINDOW_SECONDS, now)
                requests_used, requests_reset = _use(self._requests.get(name), deployment.request_window_seconds, now)
                limited[name] = {
                    "tokens_per_minute": deployment.tokens_per_minute,
                    "requests_per_minute": deployment.requests_per_minute,
                    "request_window_seconds": deployment.request_window_seconds,
                    "requests_per_window": _requests_per_window(deployment),
                    "tokens_used": tokens_used,
                    "requests_used": requests_used,
                    "window_resets_in_seconds": tokens_reset,
                    "request_window_resets_in_seconds": requests_reset,
                }
            return {"window_seconds": WINDOW_SECONDS, "deployments": limited}


def _open(windows: dict[str, _Window], name: str, seconds: int, now: float) -> _Window:
    """The deployment's current window, or a new one when the last has ended."""
    window = windows.get(name)
    if window is None or now - window.started >= seconds:
        window = windows[name] = _Window(started=now)
    return window


def _use(window: _Window | None, seconds: int, now: float) -> tuple[int, int | None]:
    """(used, seconds until it resets) for a window, or (0, None) when none is open."""
    if window is None or now - window.started >= seconds:
        return 0, None
    return window.used, _resets_in(window, seconds, now)
