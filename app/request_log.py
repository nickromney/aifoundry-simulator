"""A bounded log of recent inference requests, for the console and for tests.

Every request that reaches an inference runner, or is stopped just before
one by a fault rule or a rate limit, leaves one record: which deployment,
which operation, how it ended, what it cost and how long it took. The log
keeps the newest ``CAPACITY`` records in memory and nothing else; it is not
an audit trail. Prompts and answers are never recorded.

Azure reports the same things per deployment as the metrics ModelRequests,
TotalTokens and TimeToResponse. ``summary`` gives those per deployment over
the records still held.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

CAPACITY = 1000

# How a request ended, from the most specific cause to the least.
OUTCOMES = ("ok", "content_filter", "rate_limited", "fault", "error")


@dataclass(frozen=True)
class RequestRecord:
    sequence: int
    at: float  # seconds since the epoch
    deployment: str
    operation: str  # "chat.completions", "embeddings" or "responses"
    status: int
    outcome: str
    duration_ms: float
    total_tokens: int
    cache: str | None  # "hit" or "miss" when the semantic cache took part
    stream: bool


# What a row of ``recent`` carries: every field of a record, each a scalar. A row
# is a flat copy of these, so a record's fields must stay scalar to be listed.
FIELDS = (
    "sequence",
    "at",
    "deployment",
    "operation",
    "status",
    "outcome",
    "duration_ms",
    "total_tokens",
    "cache",
    "stream",
)


def _row(record: RequestRecord) -> dict[str, Any]:
    return {name: getattr(record, name) for name in FIELDS}


def outcome_for(status: int, *, blocked: bool, injected: bool) -> str:
    """Classify an answer: ``injected`` by a fault rule, ``blocked`` by the prompt filter, else by status."""
    if injected:
        return "fault"
    if blocked:
        return "content_filter"
    if status < 400:
        return "ok"
    if status == 429:
        return "rate_limited"
    return "error"


def _percentile(ordered: list[float], fraction: float) -> float:
    """Nearest-rank percentile of an ascending, non-empty list."""
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


class RequestLog:
    """Thread-safe ring of the newest request records."""

    def __init__(self, capacity: int = CAPACITY) -> None:
        self._lock = threading.Lock()
        self._records: deque[RequestRecord] = deque(maxlen=capacity)
        self._recorded = 0
        self.capacity = capacity
        # Replaceable so a test can fix the time a record carries.
        self.clock: Callable[[], float] = time.time

    def record(
        self,
        *,
        deployment: str,
        operation: str,
        status: int,
        outcome: str,
        duration_ms: float,
        total_tokens: int = 0,
        cache: str | None = None,
        stream: bool = False,
    ) -> RequestRecord:
        at = self.clock()
        with self._lock:
            self._recorded += 1
            record = RequestRecord(
                sequence=self._recorded,
                at=at,
                deployment=deployment,
                operation=operation,
                status=status,
                outcome=outcome,
                duration_ms=round(duration_ms, 3),
                total_tokens=total_tokens,
                cache=cache,
                stream=stream,
            )
            self._records.append(record)
            return record

    def recent(self, limit: int = 100, deployment: str | None = None) -> list[dict[str, Any]]:
        """The newest records first, at most ``limit`` of them, optionally for one deployment."""
        with self._lock:
            records = list(self._records)
        found: list[dict[str, Any]] = []
        for record in reversed(records):
            if len(found) >= limit:
                break
            if deployment is None or record.deployment == deployment:
                found.append(_row(record))
        return found

    def summary(self) -> dict[str, dict[str, Any]]:
        """Per-deployment totals over the records still held, in deployment-name order."""
        with self._lock:
            records = list(self._records)
        grouped: dict[str, list[RequestRecord]] = {}
        for record in records:
            grouped.setdefault(record.deployment, []).append(record)
        summary: dict[str, dict[str, Any]] = {}
        for name in sorted(grouped):
            rows = grouped[name]
            durations = sorted(row.duration_ms for row in rows)
            summary[name] = {
                "requests": len(rows),
                "outcomes": {outcome: sum(row.outcome == outcome for row in rows) for outcome in OUTCOMES},
                "total_tokens": sum(row.total_tokens for row in rows),
                "cache_hits": sum(row.cache == "hit" for row in rows),
                "cache_misses": sum(row.cache == "miss" for row in rows),
                "duration_ms": {
                    "p50": _percentile(durations, 0.50),
                    "p95": _percentile(durations, 0.95),
                    "max": durations[-1],
                },
            }
        return summary

    def snapshot(self, limit: int = 100, deployment: str | None = None) -> dict[str, Any]:
        with self._lock:
            recorded, held = self._recorded, len(self._records)
        return {
            "capacity": self.capacity,
            "recorded": recorded,
            "held": held,
            "summary": self.summary(),
            "requests": self.recent(limit, deployment),
        }

    def clear(self) -> int:
        """Drop every record and return how many were held. The sequence keeps counting."""
        with self._lock:
            held = len(self._records)
            self._records.clear()
            return held
