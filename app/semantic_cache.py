"""In-memory semantic cache with real vector search semantics.

Entries are partitioned per deployment (the same partitioning the Azure APIM
``azure-openai-semantic-cache-*`` policies apply per backend), scored by
cosine distance against a configurable ``score_threshold`` (APIM semantics:
lower is stricter), aged out by TTL, and capped per partition with
oldest-first eviction. Counters and a small event ring make cache behaviour
inspectable through the management surface.

Like the rate-limit counters in the sibling APIM simulator, state is
in-memory only: a restart clears the cache, and there is no cross-instance
sharing. That trade-off is documented in docs/SEMANTIC-CACHE.md.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from app.embeddings import cosine_distance

EVENT_RING_SIZE = 50


@dataclass
class CacheEntry:
    entry_id: str
    vector: list[float]
    prompt_text: str
    payload: dict[str, Any]
    created_at: float
    hits: int = 0
    options_key: str | None = None


@dataclass
class CacheLookupResult:
    entry: CacheEntry
    distance: float
    age_seconds: float


@dataclass(frozen=True)
class CacheTicket:
    """A miss that may be filled later: everything ``complete`` needs to store the answer.

    ``epoch`` is the cache's flush count when the lookup ran. A flush between
    the lookup and the store makes the ticket stale, and ``complete`` drops it.
    """

    partition_key: str
    vector: list[float]
    prompt_text: str
    options_key: str | None
    ttl_seconds: int
    max_entries: int
    epoch: int


@dataclass
class _Partition:
    entries: list[CacheEntry] = field(default_factory=list)


class SemanticCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._partitions: dict[str, _Partition] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=EVENT_RING_SIZE)
        self._epoch = 0  # bumped by every flush; see CacheTicket
        self.lookups = 0
        self.hits = 0
        self.misses = 0
        self.stores = 0
        self.evictions = 0
        self.expirations = 0

    def _prune_expired(self, partition: _Partition, ttl_seconds: int, now: float) -> None:
        keep = [entry for entry in partition.entries if now - entry.created_at < ttl_seconds]
        self.expirations += len(partition.entries) - len(keep)
        partition.entries = keep

    def lookup(
        self,
        partition_key: str,
        vector: list[float],
        *,
        score_threshold: float,
        ttl_seconds: int,
        prompt_text: str,
        options_key: str | None = None,
    ) -> CacheLookupResult | None:
        with self._lock:
            return self._lookup_locked(
                partition_key,
                vector,
                score_threshold=score_threshold,
                ttl_seconds=ttl_seconds,
                prompt_text=prompt_text,
                options_key=options_key,
            )

    def begin(
        self,
        partition_key: str,
        vector: list[float],
        *,
        score_threshold: float,
        ttl_seconds: int,
        max_entries: int,
        prompt_text: str,
        options_key: str | None = None,
    ) -> CacheLookupResult | CacheTicket:
        """Look up, and on a miss return the ticket that ``complete`` stores under.

        Callers that compute the answer after an ``await`` use this pair
        instead of ``lookup`` and ``store``: a flush while the answer is being
        computed (a deployment write, an operator flush) invalidates the
        ticket, so an answer from the earlier state is never cached.
        """
        with self._lock:
            result = self._lookup_locked(
                partition_key,
                vector,
                score_threshold=score_threshold,
                ttl_seconds=ttl_seconds,
                prompt_text=prompt_text,
                options_key=options_key,
            )
            if result is not None:
                return result
            return CacheTicket(
                partition_key=partition_key,
                vector=vector,
                prompt_text=prompt_text,
                options_key=options_key,
                ttl_seconds=ttl_seconds,
                max_entries=max_entries,
                epoch=self._epoch,
            )

    def complete(self, ticket: CacheTicket, payload: dict[str, Any]) -> str | None:
        """Store the answer for a ticket; ``None`` when a flush made the ticket stale."""
        with self._lock:
            if ticket.epoch != self._epoch:
                self._events.append(
                    {
                        "type": "discard",
                        "partition": ticket.partition_key,
                        "prompt": ticket.prompt_text[:120],
                        "reason": "flushed since lookup",
                        "at": time.time(),
                    }
                )
                return None
            return self._store_locked(
                ticket.partition_key,
                ticket.vector,
                ticket.prompt_text,
                payload,
                ttl_seconds=ticket.ttl_seconds,
                max_entries=ticket.max_entries,
                options_key=ticket.options_key,
            )

    def _lookup_locked(
        self,
        partition_key: str,
        vector: list[float],
        *,
        score_threshold: float,
        ttl_seconds: int,
        prompt_text: str,
        options_key: str | None,
    ) -> CacheLookupResult | None:
        now = time.time()
        self.lookups += 1
        partition = self._partitions.get(partition_key)
        best: tuple[CacheEntry, float] | None = None
        if partition is not None:
            self._prune_expired(partition, ttl_seconds, now)
            for entry in partition.entries:
                if entry.options_key != options_key:
                    continue
                distance = cosine_distance(vector, entry.vector)
                if best is None or distance < best[1]:
                    best = (entry, distance)
        if best is not None and best[1] <= score_threshold:
            entry, distance = best
            entry.hits += 1
            self.hits += 1
            self._events.append(
                {
                    "type": "hit",
                    "partition": partition_key,
                    "prompt": prompt_text[:120],
                    "matched_prompt": entry.prompt_text[:120],
                    "distance": round(distance, 6),
                    "entry_id": entry.entry_id,
                    "at": now,
                }
            )
            return CacheLookupResult(entry=entry, distance=distance, age_seconds=now - entry.created_at)
        self.misses += 1
        self._events.append(
            {
                "type": "miss",
                "partition": partition_key,
                "prompt": prompt_text[:120],
                "nearest_distance": round(best[1], 6) if best is not None else None,
                "at": now,
            }
        )
        return None

    def store(
        self,
        partition_key: str,
        vector: list[float],
        prompt_text: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int,
        max_entries: int,
        options_key: str | None = None,
    ) -> str:
        with self._lock:
            return self._store_locked(
                partition_key,
                vector,
                prompt_text,
                payload,
                ttl_seconds=ttl_seconds,
                max_entries=max_entries,
                options_key=options_key,
            )

    def _store_locked(
        self,
        partition_key: str,
        vector: list[float],
        prompt_text: str,
        payload: dict[str, Any],
        *,
        ttl_seconds: int,
        max_entries: int,
        options_key: str | None,
    ) -> str:
        now = time.time()
        partition = self._partitions.setdefault(partition_key, _Partition())
        self._prune_expired(partition, ttl_seconds, now)
        entry = CacheEntry(
            entry_id=f"sc_{uuid.uuid4().hex[:16]}",
            vector=vector,
            prompt_text=prompt_text,
            payload=payload,
            created_at=now,
            options_key=options_key,
        )
        partition.entries.append(entry)
        while len(partition.entries) > max_entries:
            partition.entries.pop(0)
            self.evictions += 1
        self.stores += 1
        self._events.append(
            {
                "type": "store",
                "partition": partition_key,
                "prompt": prompt_text[:120],
                "entry_id": entry.entry_id,
                "at": now,
            }
        )
        return entry.entry_id

    def flush(self) -> int:
        with self._lock:
            cleared = sum(len(partition.entries) for partition in self._partitions.values())
            self._partitions.clear()
            self._epoch += 1
            self._events.append({"type": "flush", "cleared_entries": cleared, "at": time.time()})
            return cleared

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            partitions = {
                key: {
                    "entries": len(partition.entries),
                    "prompts": [entry.prompt_text[:120] for entry in partition.entries[-10:]],
                }
                for key, partition in self._partitions.items()
            }
            total_entries = sum(len(partition.entries) for partition in self._partitions.values())
            hit_rate = self.hits / self.lookups if self.lookups else None
            return {
                "entries": total_entries,
                "lookups": self.lookups,
                "hits": self.hits,
                "misses": self.misses,
                "stores": self.stores,
                "evictions": self.evictions,
                "expirations": self.expirations,
                "hit_rate": hit_rate,
                "partitions": partitions,
            }

    def events(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)
