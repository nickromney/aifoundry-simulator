"""Per-deployment token and request rate limits.

Azure OpenAI gives every deployment a tokens-per-minute (TPM) quota and a
requests-per-minute (RPM) limit, and answers 429 with ``Retry-After`` once one
is spent. A deployment here may declare ``tokens_per_minute``,
``requests_per_minute`` or both; one that declares neither is never limited
and costs one attribute check per request.

The model is deliberately simple (docs/RATE-LIMITS.md, ADR 0004):

- requests are given back one at a time, as a live deployment gave them back:
  an admitted request is owed, one owed request is given back every
  ``60 / requests_per_minute`` seconds, continuously, and a request is admitted
  while less than a window's worth (``requests_per_minute``, or its share of
  ``request_window_seconds``) is owed. So a burst gets one more than the limit,
  as live gave it: by then a fraction of the first has been given back;
- tokens have a fixed 60-second window per deployment, opened by the first
  request after the previous one ended;
- a request is charged when it arrives, for the caller's estimate of its
  prompt (``app.wire.arrival_tokens``), as a live deployment charged it. One
  whose estimate is more than the window has left is refused before it runs,
  and so is any request once nothing is left. What the answer then reports in
  ``usage`` is not charged. A semantic-cache hit is given its estimate back.

What a client or a gateway keys on is 429, ``Retry-After``, and the
``x-ratelimit-*`` headers.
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
# Sums of a fractional interval drift by far less than this; no limit is finer than a second.
_SLACK = 1e-6


@dataclass
class _Window:
    started: float
    used: int = 0


@dataclass(frozen=True)
class _Owed:
    """Requests not yet given back as of ``since``; a fraction is one partly given back."""

    requests: float
    since: float


def _resets_in(window: _Window, seconds: int, now: float) -> int:
    """Whole seconds until a window of this length ends, never below 1."""
    return max(1, math.ceil(seconds - (now - window.started)))


def _whole(amount: float) -> int:
    """``amount`` rounded up, but for the drift of adding fractional intervals."""
    return math.ceil(amount - _SLACK)


@dataclass(frozen=True)
class Admission:
    """The limiter's answer for one request to a limited deployment."""

    # "tokens" or "requests" when refused.
    exceeded: str | None
    # At most this many requests are owed at once; fewer than ``requests_per_minute`` when the window is shorter.
    limit_requests: int | None
    # To the nearest whole request, as live reported it: -1 once more than half a request over the limit is owed.
    remaining_requests: int | None
    # Seconds until every request is given back, rounded down as live did.
    reset_requests_seconds: int
    request_window_seconds: int
    limit_tokens: int | None
    remaining_tokens: int | None
    reset_tokens_seconds: int
    # Seconds until one request is given back to a caller the request limit refused.
    retry_requests_seconds: int = 1

    @property
    def allowed(self) -> bool:
        return self.exceeded is None

    @property
    def retry_after_seconds(self) -> int:
        """Seconds until the limit that refused the request lets one through."""
        return self.reset_tokens_seconds if self.exceeded == "tokens" else self.retry_requests_seconds

    def headers(self, *, totals_only: bool = False) -> dict[str, str]:
        """The ``x-ratelimit-*`` headers for the limits that are set.

        ``totals_only`` is what a live embeddings answer carried: the token limit and what is left of it.
        """
        found: dict[str, int | None] = {}
        if self.limit_requests is not None and not totals_only:
            found["x-ratelimit-limit-requests"] = self.limit_requests
            found["x-ratelimit-remaining-requests"] = self.remaining_requests
            found["x-ratelimit-reset-requests"] = self.reset_requests_seconds
            found["x-ratelimit-renewalperiod-requests"] = self.request_window_seconds
        if self.limit_tokens is not None:
            found["x-ratelimit-limit-tokens"] = self.limit_tokens
            found["x-ratelimit-remaining-tokens"] = self.remaining_tokens
            if not totals_only:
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


def _interval(deployment: Deployment) -> float:
    """Seconds a request is owed for before it is given back; 0 with no request limit."""
    return WINDOW_SECONDS / deployment.requests_per_minute if deployment.requests_per_minute else 0.0


class RateLimiter:
    """Thread-safe process-local rate-limit state per limited deployment."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[str, _Owed] = {}
        self._tokens: dict[str, _Window] = {}
        # Replaceable so a test can move time instead of sleeping through a window.
        self.clock: Callable[[], float] = time.monotonic

    def _owed(self, deployment: Deployment, now: float) -> float:
        """Requests the deployment is still owed, at its current rate of giving them back."""
        owed, interval = self._requests.get(deployment.name), _interval(deployment)
        if owed is None or not interval:
            return 0.0
        return max(0.0, owed.requests - (now - owed.since) / interval)

    def _admission(self, deployment: Deployment, owed: float, tokens: _Window, now: float) -> Admission:
        limit, interval = _requests_per_window(deployment), _interval(deployment)
        return Admission(
            exceeded=None,
            limit_requests=limit,
            remaining_requests=None if limit is None else math.floor(limit - owed + 0.5),
            reset_requests_seconds=math.floor(owed * interval + _SLACK),
            request_window_seconds=deployment.request_window_seconds,
            limit_tokens=deployment.tokens_per_minute,
            remaining_tokens=_remaining(deployment.tokens_per_minute, tokens.used),
            reset_tokens_seconds=_resets_in(tokens, WINDOW_SECONDS, now),
            # One more fits once what is owed would be given back within the request window.
            retry_requests_seconds=max(1, _whole(owed * interval - deployment.request_window_seconds)),
        )

    def _refusal(
        self, deployment: Deployment, owed: float, window: _Window, now: float, *, no_requests: bool, no_tokens: bool
    ) -> Admission:
        """The one refusal to return: by the limit that is spent, or the longer wait when both are."""
        found = self._admission(deployment, owed, window, now)
        if no_requests and not (no_tokens and found.reset_tokens_seconds > found.retry_requests_seconds):
            # The refused request is not counted in what is reported: live's only held what it had admitted.
            return replace(found, exceeded="requests")
        # A refusal by the token limit reports nothing left, as live did.
        return replace(found, exceeded="tokens", remaining_tokens=0)

    def admit(self, deployment: Deployment, tokens: int = 0) -> Admission | None:
        """Count one request and its ``tokens`` against ``deployment``, or refuse it. None when it has no limits."""
        if deployment.tokens_per_minute is None and deployment.requests_per_minute is None:
            return None
        now = self.clock()
        with self._lock:
            owed = self._owed(deployment, now)
            window = _open(self._tokens, deployment.name, WINDOW_SECONDS, now)
            limit = _requests_per_window(deployment)
            # A part of a request left is enough, as live had it.
            no_requests = limit is not None and _whole(limit - owed) < 1
            left = _remaining(deployment.tokens_per_minute, window.used)
            # Nothing left, or less than this request is estimated to need.
            no_tokens = left is not None and left < max(1, tokens)
            if no_requests or no_tokens:
                return self._refusal(deployment, owed, window, now, no_requests=no_requests, no_tokens=no_tokens)
            if limit is not None:
                self._requests[deployment.name] = _Owed(owed + 1, now)
            window.used += max(0, tokens)
            return self._admission(deployment, owed + 1, window, now)

    def settle(self, deployment: Deployment, admission: Admission, refund: int = 0) -> Admission:
        """``admission`` with the tokens left once its request is answered, after giving ``refund`` back.

        The request limit's part is as it was on arrival: live's first answer of a minute said a reset of 6 at
        10 a minute however long the model took.
        """
        now = self.clock()
        with self._lock:
            # A window dropped or ended while the request ran is not brought back: nothing is refunded to it.
            spent = self._tokens.get(deployment.name)
            if spent is None or now - spent.started >= WINDOW_SECONDS:
                spent = _Window(started=now)
            spent.used = max(0, spent.used - refund)
            return replace(
                admission,
                remaining_tokens=_remaining(deployment.tokens_per_minute, spent.used),
                reset_tokens_seconds=_resets_in(spent, WINDOW_SECONDS, now),
            )

    def snapshot(self, deployments: dict[str, Deployment]) -> dict[str, Any]:
        """Limits and current use for every limited deployment."""
        now = self.clock()
        with self._lock:
            limited = {}
            for name, deployment in deployments.items():
                if deployment.tokens_per_minute is None and deployment.requests_per_minute is None:
                    continue
                tokens_used, tokens_reset = _use(self._tokens.get(name), WINDOW_SECONDS, now)
                owed = self._owed(deployment, now)
                limited[name] = {
                    "tokens_per_minute": deployment.tokens_per_minute,
                    "requests_per_minute": deployment.requests_per_minute,
                    "request_window_seconds": deployment.request_window_seconds,
                    "requests_per_window": _requests_per_window(deployment),
                    "tokens_used": tokens_used,
                    # Requests not yet given back, and the seconds until all of them are.
                    "requests_used": _whole(owed),
                    "window_resets_in_seconds": tokens_reset,
                    "request_window_resets_in_seconds": _whole(owed * _interval(deployment)) or None,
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
