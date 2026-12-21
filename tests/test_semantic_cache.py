from __future__ import annotations

import asyncio
import json
import math
import random
import struct
import uuid
from typing import Any

import httpx
import pytest

import app.semantic_cache as semantic_cache_module
from app.embeddings import embed_text
from app.main import create_app
from app.semantic_cache import CacheLookupResult, CacheTicket, SemanticCache
from tests.conftest import ADMIN_HEADERS, API_HEADERS, CHAT_PATH, CS_VERSION, base_config, chat_body


@pytest.mark.contract("SEMCACHE-LOOKUP-HIT")
def test_miss_then_hit(client):
    first = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("What is the capital of France?"))
    assert first.status_code == 200
    assert first.headers["x-semantic-cache"] == "miss"
    second = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("What is the capital of France???"))
    assert second.status_code == 200
    assert second.headers["x-semantic-cache"] == "hit"
    assert float(second.headers["x-semantic-cache-score"]) < 0.1
    assert "age" in second.headers
    # the cached payload is returned verbatim: same completion id proves the hit
    assert second.json()["id"] == first.json()["id"]


@pytest.mark.contract("SEMCACHE-THRESHOLD")
def test_lookup_at_exact_dot_product_threshold():
    stored = embed_text("catalog item 0 details")
    query = embed_text("catalog item 54 details")
    # Rounding each product before summing matters at this pair's threshold.
    threshold = 1.0 - sum(a * b for a, b in zip(query, stored, strict=True))
    cache = SemanticCache()
    cache.store("part", stored, "stored", {}, ttl_seconds=60, max_entries=1)

    below = math.nextafter(threshold, -math.inf)
    assert cache.lookup("part", query, score_threshold=below, ttl_seconds=60, prompt_text="query") is None
    hit = cache.lookup("part", query, score_threshold=threshold, ttl_seconds=60, prompt_text="query")
    assert hit is not None and hit.distance == threshold


@pytest.mark.contract("SEMCACHE-THRESHOLD")
def test_dissimilar_prompt_misses(client):
    client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("What is the capital of France?"))
    other = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("How do I bake sourdough bread?"))
    assert other.headers["x-semantic-cache"] == "miss"
    # single-word swaps stay below the default threshold too — the classic
    # wrong-answer hazard the score_threshold exists to control
    spain = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("What is the capital of Spain?"))
    assert spain.headers["x-semantic-cache"] == "miss"


@pytest.mark.contract("SEMCACHE-SYSTEM-PROMPT")
def test_system_prompt_changes_cache_position(client):
    body = chat_body("What is the capital of France?")
    client.post(CHAT_PATH, headers=API_HEADERS, json=body)
    with_system = {
        "messages": [
            {"role": "system", "content": "Answer in Latin with extensive historical commentary."},
            {"role": "user", "content": "What is the capital of France?"},
        ]
    }
    response = client.post(CHAT_PATH, headers=API_HEADERS, json=with_system)
    assert response.headers["x-semantic-cache"] == "miss"


@pytest.mark.contract("SEMCACHE-PARTITION")
def test_partition_per_deployment(make_client):
    document = base_config()
    document["deployments"].append(
        {
            "name": "gpt-second",
            "model": "gpt-4o-mini",
            "kind": "chat",
            "content_filter": None,
            "semantic_cache": {"enabled": True},
        }
    )
    client = make_client(document)
    client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Shared question?"))
    other = client.post(
        "/openai/deployments/gpt-second/chat/completions?api-version=2024-10-21",
        headers=API_HEADERS,
        json=chat_body("Shared question?"),
    )
    assert other.headers["x-semantic-cache"] == "miss"


@pytest.mark.contract("SEMCACHE-DISABLED")
def test_disabled_deployment_has_no_cache_headers(client):
    response = client.post(
        "/openai/deployments/gpt-nofilter/chat/completions?api-version=2024-10-21",
        headers=API_HEADERS,
        json=chat_body("hello"),
    )
    assert response.status_code == 200
    assert "x-semantic-cache" not in response.headers


@pytest.mark.contract("SEMCACHE-STREAM-REPLAY")
def test_streaming_replay_on_hit(client):
    first = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Stream cache demo"))
    assert first.headers["x-semantic-cache"] == "miss"
    replay = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Stream cache demo", stream=True))
    assert replay.status_code == 200
    assert replay.headers["x-semantic-cache"] == "hit"
    assert replay.headers["content-type"].startswith("text/event-stream")
    assert replay.text.rstrip().endswith("data: [DONE]")
    assert first.json()["id"] in replay.text


@pytest.mark.contract("SEMCACHE-FLUSH")
def test_management_flush(client):
    client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Cache me"))
    stats = client.get("/foundry/management/semantic-cache", headers=ADMIN_HEADERS).json()
    assert stats["entries"] == 1
    flush = client.delete("/foundry/management/semantic-cache", headers=ADMIN_HEADERS)
    assert flush.status_code == 200
    assert flush.json()["cleared_entries"] == 1
    after = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Cache me"))
    assert after.headers["x-semantic-cache"] == "miss"


@pytest.mark.contract("SEMCACHE-STATS")
def test_stats_and_events(client):
    client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Question one"))
    client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Question one"))
    stats = client.get("/foundry/management/semantic-cache", headers=ADMIN_HEADERS).json()
    assert stats["lookups"] == 2
    assert stats["hits"] == 1
    assert stats["misses"] == 1
    assert stats["stores"] == 1
    assert stats["hit_rate"] == 0.5
    events = client.get("/foundry/management/semantic-cache/events", headers=ADMIN_HEADERS).json()["events"]
    assert [event["type"] for event in events] == ["miss", "store", "hit"]


@pytest.mark.contract("SEMCACHE-OUTPUT-FILTER-SKIP")
def test_output_filtered_response_not_cached(client):
    body = chat_body("Tell me about [simulate:output-violence=6] safely")
    first = client.post(CHAT_PATH, headers=API_HEADERS, json=body)
    assert first.status_code == 200
    assert first.json()["choices"][0]["finish_reason"] == "content_filter"
    stats = client.get("/foundry/management/semantic-cache", headers=ADMIN_HEADERS).json()
    assert stats["stores"] == 0


@pytest.mark.contract("SEMCACHE-TTL")
def test_ttl_expiry(monkeypatch):
    cache = SemanticCache()
    vector = embed_text("hello")
    now = {"value": 1000.0}

    class FakeTime:
        @staticmethod
        def time() -> float:
            return now["value"]

    monkeypatch.setattr(semantic_cache_module, "time", FakeTime)
    cache.store("part", vector, "hello", {"id": "x"}, ttl_seconds=10, max_entries=5)
    hit = cache.lookup("part", vector, score_threshold=0.05, ttl_seconds=10, prompt_text="hello")
    assert hit is not None
    now["value"] += 11
    expired = cache.lookup("part", vector, score_threshold=0.05, ttl_seconds=10, prompt_text="hello")
    assert expired is None
    assert cache.expirations == 1


@pytest.mark.contract("SEMCACHE-EVICTION")
def test_max_entries_eviction():
    cache = SemanticCache()
    for index in range(4):
        cache.store(
            "part",
            embed_text(f"completely different topic number {index}"),
            f"prompt {index}",
            {"id": str(index)},
            ttl_seconds=60,
            max_entries=2,
        )
    assert cache.evictions == 2
    snapshot = cache.snapshot()
    assert snapshot["entries"] == 2
    assert snapshot["partitions"]["part"]["prompts"] == ["prompt 2", "prompt 3"]


@pytest.mark.contract("SEMCACHE-FLUSH")
def test_flush_between_lookup_and_store_drops_the_answer():
    cache = SemanticCache()
    vector = embed_text("hello")

    def begin() -> CacheLookupResult | CacheTicket:
        return cache.begin("part", vector, score_threshold=0.05, ttl_seconds=60, max_entries=5, prompt_text="hello")

    stale = begin()
    assert isinstance(stale, CacheTicket)
    cache.flush()
    assert cache.complete(stale, {"id": "old"}) is None
    assert cache.snapshot()["entries"] == 0
    assert cache.events()[-1]["type"] == "discard"

    fresh = begin()
    assert isinstance(fresh, CacheTicket)
    assert cache.complete(fresh, {"id": "new"}) is not None
    hit = begin()
    assert isinstance(hit, CacheLookupResult) and hit.entry.payload == {"id": "new"}


@pytest.mark.contract("SEMCACHE-FLUSH")
def test_deployment_write_during_a_slow_request_leaves_nothing_cached(tmp_path):
    """A request waiting out latency_ms must not cache its answer after a deployment write.

    Before the ticket, the in-flight request stored a 256-dimension vector
    after the write had flushed the cache and moved the embeddings deployment
    to 64 dimensions; the next lookup then failed comparing the two.
    """
    document = base_config()
    document["deployments"][0]["latency_ms"] = 150
    config_path = tmp_path / "foundry.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")
    app = create_app(config_path)
    resized = {"model": "text-embedding-3-small", "kind": "embeddings", "dimensions": 64, "content_filter": None}

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response, dict]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            slow = asyncio.create_task(http.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("capital of France?")))
            await asyncio.sleep(0.03)
            write = await http.put(
                "/foundry/management/deployments/text-embedding-demo", headers=ADMIN_HEADERS, json=resized
            )
            first = await slow
            second = await http.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("capital of France?"))
            stats = (await http.get("/foundry/management/semantic-cache", headers=ADMIN_HEADERS)).json()
            return write, first, second, stats

    write, first, second, stats = asyncio.run(scenario())
    assert write.status_code == 200
    assert first.status_code == 200 and first.headers["x-semantic-cache"] == "miss"
    # The stale answer was dropped, so this is a clean miss that then stores.
    assert second.status_code == 200 and second.headers["x-semantic-cache"] == "miss"
    assert stats["entries"] == 1 and stats["stores"] == 1


# Filter policy and blocklist writes (review C2). A hit replays a finished,
# already filtered payload, so a write that changes what the filters would
# say must flush the cache, through either the management API or the Content
# Safety data plane. Rejected writes change nothing and keep valid hits.

PONG = "Return pong."
COMPLETION_TERM = "Simulated completion"
FILTER_PATH = "/foundry/management/content-filters/default"
CS_ITEMS = f"/contentsafety/text/blocklists/demo-blocklist:addOrUpdateBlocklistItems?{CS_VERSION}"
CS_REMOVE = f"/contentsafety/text/blocklists/demo-blocklist:removeBlocklistItems?{CS_VERSION}"


def _item_path(item_id: str) -> str:
    return f"/foundry/management/blocklists/demo-blocklist/items/{item_id}"


def _filter(**changes) -> dict:
    policy = {
        "categories": {"hate": "medium", "self_harm": "medium", "sexual": "medium", "violence": "medium"},
        "prompt_shield": True,
        "blocklists": ["demo-blocklist"],
        "output_filter": True,
    }
    return {**policy, **changes}


def _ask(client, *, stream: bool = False) -> httpx.Response:
    body = chat_body(PONG, stream=True) if stream else chat_body(PONG)
    return client.post(CHAT_PATH, headers=API_HEADERS, json=body)


def _finish(response: httpx.Response) -> str:
    return response.json()["choices"][0]["finish_reason"]


def _stats(client) -> dict:
    return client.get("/foundry/management/semantic-cache", headers=ADMIN_HEADERS).json()


def _add_item_management(client, text: str = COMPLETION_TERM, item_id: str = "c2-term") -> None:
    response = client.put(_item_path(item_id), headers=ADMIN_HEADERS, json={"text": text})
    assert response.status_code in (200, 201), response.text


def _add_item_content_safety(client, text: str = COMPLETION_TERM, item_id: str = "c2-term") -> None:
    response = client.post(
        CS_ITEMS, headers=API_HEADERS, json={"blocklistItems": [{"blocklistItemId": item_id, "text": text}]}
    )
    assert response.status_code == 200, response.text


def _attach_output(client) -> None:
    response = client.put(FILTER_PATH, headers=ADMIN_HEADERS, json=_filter(output_blocklists=["demo-blocklist"]))
    assert response.status_code == 200, response.text


def _annotate(client) -> None:
    response = client.put(FILTER_PATH, headers=ADMIN_HEADERS, json=_filter(annotate_blocklists=["demo-blocklist"]))
    assert response.status_code == 200, response.text


def _prime(client) -> httpx.Response:
    first = _ask(client)
    assert first.headers["x-semantic-cache"] == "miss" and _finish(first) == "stop"
    again = _ask(client)
    assert again.headers["x-semantic-cache"] == "hit" and _finish(again) == "stop"
    return first


@pytest.mark.contract("SEMCACHE-FLUSH")
@pytest.mark.parametrize(
    ("setup", "change"),
    [
        pytest.param(_add_item_management, _attach_output, id="attach-output-blocklist"),
        pytest.param(_attach_output, _add_item_management, id="management-item"),
        pytest.param(_attach_output, _add_item_content_safety, id="content-safety-item"),
    ],
)
def test_policy_or_item_write_flushes_a_finished_answer(client, setup, change):
    """The review's sequence: prime "Return pong.", then make its answer filterable."""
    setup(client)
    _prime(client)
    change(client)

    after = _ask(client)
    assert after.headers["x-semantic-cache"] == "miss"
    assert _finish(after) == "content_filter"
    # A blocked answer is never cached: the next request is filtered afresh.
    stores = _stats(client)["stores"]
    again = _ask(client)
    assert again.headers["x-semantic-cache"] == "miss" and _finish(again) == "content_filter"
    assert _stats(client)["stores"] == stores


@pytest.mark.contract("SEMCACHE-FLUSH")
def test_policy_write_flushes_streamed_replay(client):
    _attach_output(client)
    _prime(client)
    _add_item_content_safety(client)

    streamed = _ask(client, stream=True)
    assert streamed.status_code == 200
    assert streamed.headers["x-semantic-cache"] == "miss"
    assert '"finish_reason":"content_filter"' in streamed.text.replace(" ", "")


def _annotation(response: httpx.Response) -> dict | None:
    return response.json()["choices"][0]["content_filter_results"].get("custom_blocklists")


@pytest.mark.contract("SEMCACHE-FLUSH")
def test_annotation_change_flushes_and_annotated_answer_is_cached(client):
    _add_item_management(client)
    _prime(client)
    _annotate(client)

    annotated = _ask(client)
    assert annotated.headers["x-semantic-cache"] == "miss" and _finish(annotated) == "stop"
    assert _annotation(annotated) == {
        "filtered": False,
        "details": [{"filtered": False, "id": "demo-blocklist", "block_item_id": "c2-term"}],
    }
    # Annotating, not blocking, so the annotated answer is cached and replayed.
    replay = _ask(client)
    assert replay.headers["x-semantic-cache"] == "hit"
    assert _annotation(replay) == _annotation(annotated)


@pytest.mark.contract("SEMCACHE-FLUSH")
@pytest.mark.parametrize("surface", ["management", "content-safety"])
def test_item_removal_flushes_a_stale_annotation(client, surface):
    _add_item_management(client)
    _annotate(client)
    first = _ask(client)
    assert _annotation(first) is not None
    assert _ask(client).headers["x-semantic-cache"] == "hit"

    if surface == "management":
        assert client.delete(_item_path("c2-term"), headers=ADMIN_HEADERS).status_code == 204
    else:
        removed = client.post(CS_REMOVE, headers=API_HEADERS, json={"blocklistItemIds": ["c2-term"]})
        assert removed.status_code == 204

    after = _ask(client)
    assert after.headers["x-semantic-cache"] == "miss"
    assert _annotation(after) is None


@pytest.mark.contract("SEMCACHE-FLUSH")
def test_rejected_policy_and_item_writes_keep_valid_hits(client):
    primed = _prime(client)
    rejected = [
        client.put(FILTER_PATH, headers=ADMIN_HEADERS, json=_filter(output_blocklists=["no-such-list"])),
        client.put(FILTER_PATH, headers=ADMIN_HEADERS, json=_filter(prompt_shield="yes")),
        client.put(_item_path("bad"), headers=ADMIN_HEADERS, json={"text": "(", "is_regex": True}),
        client.put("/foundry/management/blocklists/ghost/items/x", headers=ADMIN_HEADERS, json={"text": "x"}),
        client.post(
            CS_ITEMS,
            headers=API_HEADERS,
            json={"blocklistItems": [{"text": COMPLETION_TERM}, {"text": "(", "isRegex": True}]},
        ),
        client.post(CS_ITEMS, headers=API_HEADERS, json={"blocklistItems": [{"text": "x" * 129}]}),
        client.delete(_item_path("never-existed"), headers=ADMIN_HEADERS),
    ]
    assert [response.status_code for response in rejected] == [422, 422, 422, 404, 400, 400, 404]
    stats = _stats(client)
    hit = _ask(client)
    assert hit.headers["x-semantic-cache"] == "hit"
    assert hit.json()["id"] == primed.json()["id"]
    assert stats["entries"] == 1


@pytest.mark.contract("SEMCACHE-FLUSH")
def test_prompt_check_still_runs_before_a_hit(client):
    """A prompt-side block needs no flush: the prompt is checked before every lookup."""
    _prime(client)
    stats = _stats(client)
    # A write that does not touch a filter's rules may leave the entry; either
    # way the prompt filter must refuse before the cache is consulted.
    client.post(CS_ITEMS, headers=API_HEADERS, json={"blocklistItems": [{"blocklistItemId": "pong", "text": "pong"}]})
    blocked = _ask(client)
    assert blocked.status_code == 400
    assert "x-semantic-cache" not in blocked.headers
    assert _stats(client)["lookups"] == stats["lookups"]


@pytest.mark.contract("SEMCACHE-FLUSH")
def test_blocklist_write_during_a_slow_request_discards_its_answer(tmp_path):
    """The in-flight answer belongs to the request that started under the old rules.

    The prompt was checked before the write, so its prompt annotation is
    stale; storing it would replay that stale annotation to later callers.
    """
    document = base_config()
    document["deployments"][0]["latency_ms"] = 150
    # An annotate-only list: demo-blocklist also blocks prompts.
    document["blocklists"].append({"name": "notes", "items": []})
    document["content_filters"][0]["annotate_blocklists"] = ["notes"]
    config_path = tmp_path / "foundry.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")
    app = create_app(config_path)

    def prompt_annotation(response: httpx.Response) -> dict | None:
        return response.json()["prompt_filter_results"][0]["content_filter_results"].get("custom_blocklists")

    async def scenario() -> tuple[httpx.Response, httpx.Response, httpx.Response, dict, list]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            slow = asyncio.create_task(http.post(CHAT_PATH, headers=API_HEADERS, json=chat_body(PONG)))
            await asyncio.sleep(0.03)
            write = await http.post(
                CS_ITEMS.replace("demo-blocklist", "notes"),
                headers=API_HEADERS,
                json={"blocklistItems": [{"blocklistItemId": "pong", "text": "pong"}]},
            )
            first = await slow
            second = await http.post(CHAT_PATH, headers=API_HEADERS, json=chat_body(PONG))
            stats = (await http.get("/foundry/management/semantic-cache", headers=ADMIN_HEADERS)).json()
            events = (await http.get("/foundry/management/semantic-cache/events", headers=ADMIN_HEADERS)).json()
            return write, first, second, stats, events["events"]

    write, first, second, stats, events = asyncio.run(scenario())
    assert write.status_code == 200
    assert first.headers["x-semantic-cache"] == "miss"
    assert prompt_annotation(first) is None
    assert "discard" in [event["type"] for event in events]
    assert second.headers["x-semantic-cache"] == "miss"
    assert prompt_annotation(second) == {
        "filtered": False,
        "details": [{"filtered": False, "id": "notes", "block_item_id": "pong"}],
    }
    assert stats["entries"] == 1 and stats["stores"] == 1


# Sparse scanning. The cache scans an entry through its non-zero components when the
# query is a list of finite floats; the reference below scans every component, as the
# cache did before, and every result, event and counter must have the same bits.


def _dense_cosine_distance(first, second):
    """cosine_distance as it was before the cache scanned sparse entries: verbatim from the base commit."""
    from itertools import starmap
    from operator import mul

    if len(first) != len(second):
        raise ValueError("vectors must share dimensions")
    return 1.0 - sum(starmap(mul, zip(first, second, strict=True)))


class _DenseScanCache(SemanticCache):
    """SemanticCache with ``_lookup_locked`` as it was before sparse scanning, verbatim but for the oracle distance."""

    def _lookup_locked(self, partition_key, vector, *, score_threshold, ttl_seconds, prompt_text, options_key):
        now = semantic_cache_module.time.time()
        self.lookups += 1
        partition = self._partitions.get(partition_key)
        best = None
        if partition is not None:
            self._prune_expired(partition, ttl_seconds, now)
            for entry in partition.entries:
                if entry.options_key != options_key:
                    continue
                distance = _dense_cosine_distance(vector, entry.vector)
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


def _bits(value):
    """Floats as their bytes (NaN payloads and signed zeros included), recursively."""
    if type(value) is float:
        return ("float", struct.pack("<d", value))
    if isinstance(value, dict):
        return {key: _bits(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_bits(item) for item in value]
    return value


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now


class _Ids:
    def __init__(self):
        self.count = 0

    def uuid4(self):
        self.count += 1
        return uuid.UUID(int=self.count)


_PALETTE = [-0.0, 5e-324, -5e-324, 1e-310, 1.0, -1.0, 0.25, -0.75, 0.1, 1 / 3, 1e-200, 3.0, 1e16, -1e16, 2.0**53]
_HUGE = [1e308, -1e308, 1e200]
_NON_FINITE = [math.inf, -math.inf, math.nan]


def _vector(seed, dimensions, zeros, kind):
    """A vector drawn from a seeded generator: cheap to draw at 256 or 1,536 dimensions."""
    rng = random.Random(seed)
    if kind == "embedding":
        return embed_text(
            " ".join(rng.choice(["capital", "france", "item", "54", "bread", "x" * 130]) for _ in range(seed % 9)),
            dimensions,
        )
    palette = _PALETTE + (_NON_FINITE if kind == "non-finite" else []) + (_HUGE if kind == "huge" else [])
    vector = [0.0 if rng.random() < zeros else rng.choice(palette) for _ in range(dimensions)]
    if kind == "ints" and vector:
        vector[rng.randrange(dimensions)] = rng.choice([0, 1, True])
    if kind == "tuple":
        return tuple(vector)
    return vector


def _run_operations(cache, operations, monkeypatch):
    clock, ids = _Clock(), _Ids()
    monkeypatch.setattr(semantic_cache_module, "time", clock)
    monkeypatch.setattr(semantic_cache_module, "uuid", ids)
    log = []
    stored = []
    for operation in operations:
        name = operation[0]
        try:
            if name in ("store", "restore"):
                _, partition, vector, options_key, ttl, max_entries = operation
                if name == "restore":
                    # The same components as an earlier entry: a tie the first entry must win.
                    vector = list(stored[vector % len(stored)]) if stored else [0.0]
                stored.append(vector)
                log.append(
                    (
                        "store",
                        cache.store(
                            partition,
                            vector,
                            "p" * 130,
                            {},
                            ttl_seconds=ttl,
                            max_entries=max_entries,
                            options_key=options_key,
                        ),
                    )
                )
            elif name in ("lookup", "lookup-stored"):
                _, partition, vector, threshold, ttl, options_key, at_entry = operation
                if name == "lookup-stored":
                    vector = list(stored[vector % len(stored)]) if stored else [0.0]
                if at_entry is not None and stored:
                    # A threshold exactly at the oracle's distance to one stored vector.
                    try:
                        threshold = _dense_cosine_distance(vector, stored[at_entry % len(stored)])
                    except ValueError:
                        pass
                found = cache.lookup(
                    partition,
                    vector,
                    score_threshold=threshold,
                    ttl_seconds=ttl,
                    prompt_text="q",
                    options_key=options_key,
                )
                log.append(
                    (
                        "lookup",
                        None
                        if found is None
                        else (found.entry.entry_id, found.entry.hits, found.distance, found.age_seconds),
                    )
                )
            elif name == "begin":
                _, partition, vector, threshold, ttl = operation
                found = cache.begin(
                    partition, vector, score_threshold=threshold, ttl_seconds=ttl, max_entries=4, prompt_text="b"
                )
                if isinstance(found, CacheTicket):
                    log.append(("begin", "ticket", cache.complete(found, {"n": len(log)})))
                else:
                    log.append(("begin", found.entry.entry_id, found.distance))
            elif name == "flush":
                log.append(("flush", cache.flush()))
            elif name == "advance":
                clock.now += operation[1]
        except (ValueError, TypeError) as error:
            log.append(("error", type(error).__name__, str(error)))
    log.append(("snapshot", cache.snapshot()))
    log.append(("events", cache.events()))
    log.append(("counters", cache.lookups, cache.hits, cache.misses, cache.stores, cache.evictions, cache.expirations))
    return _bits(log)


def _assert_same_as_dense_scan(operations, monkeypatch):
    mine = _run_operations(SemanticCache(), operations, monkeypatch)
    theirs = _run_operations(_DenseScanCache(), operations, monkeypatch)
    assert mine == theirs


def _operations_strategy():
    from hypothesis import strategies as st

    def operations(dimensions):
        kinds = st.sampled_from(["finite"] * 5 + ["huge", "non-finite", "embedding", "embedding", "ints", "tuple"])
        # Mostly the example's own dimensions, sometimes another, to reach the mismatch error.
        sizes = st.sampled_from([dimensions] * 9 + [3])
        vectors = st.builds(_vector, st.integers(0, 2**32), sizes, st.sampled_from([0.5, 0.8, 0.95, 1.0]), kinds)
        partitions = st.sampled_from(["a", "a", "a", "b"])
        options = st.sampled_from([None, None, None, "o"])
        thresholds = st.sampled_from([-1.0, 0.0, 0.1, 0.5, 1.0, 1.5, 2.0, math.inf, math.nan])
        ttls = st.sampled_from([5, 60])
        earlier = st.integers(0, 50)
        at_entry = st.none() | earlier
        operation = st.one_of(
            st.tuples(st.just("store"), partitions, vectors, options, ttls, st.sampled_from([2, 4, 50])),
            st.tuples(st.just("store"), partitions, vectors, options, ttls, st.sampled_from([4, 50])),
            st.tuples(st.just("restore"), partitions, earlier, options, ttls, st.sampled_from([4, 50])),
            st.tuples(st.just("lookup"), partitions, vectors, thresholds, ttls, options, at_entry),
            st.tuples(st.just("lookup"), partitions, vectors, thresholds, ttls, options, at_entry),
            st.tuples(st.just("lookup-stored"), partitions, earlier, thresholds, ttls, options, at_entry),
            st.tuples(st.just("begin"), partitions, vectors, thresholds, ttls),
            st.tuples(st.just("flush")),
            st.tuples(st.just("advance"), st.sampled_from([0.0, 1.0, 4.999, 5.0, 61.0])),
        )
        return st.lists(operation, min_size=6, max_size=40)

    return st.sampled_from([1, 8, 8, 64, 256]).flatmap(operations)


@pytest.mark.contract("SEMCACHE-THRESHOLD")
def test_sparse_scan_matches_the_dense_scan_on_random_operations(monkeypatch):
    from hypothesis import given

    @given(operations=_operations_strategy())
    def check(operations):
        _assert_same_as_dense_scan(operations, monkeypatch)

    check()


def _hand_picked_pairs():
    """(query, entry) pairs: zeros of both signs, denormals, overflowing products, infinities, NaN, cancellation."""
    inf, nan = math.inf, math.nan
    pairs = [
        ([1.0, 0.0, 0.0], [0.0, 0.0, 0.0]),
        ([inf, 0.0, 0.0], [0.0, 1.0, 0.0]),
        ([nan, 1.0], [0.0, 1.0]),
        ([1.0, -0.0], [-0.0, 1.0]),
        ([-0.0, -0.0], [-0.0, -0.0]),
        ([5e-324, 1.0, 0.0], [5e-324, 0.0, 3.0]),
        ([1e308, 1e308, 1.0], [1e308, 1e308, 0.0]),
        ([1e308, -1e308, 2.0], [1e308, 1e308, 0.0]),
        ([1e16, 1.0, -1e16, 0.5], [1.0, 1.0, 1.0, 0.0]),
        ([1.0, 1e100, 1.0, -1e100], [1.0, 1.0, 0.0, 1.0]),
        ([0.5, 0.5], [inf, 0.0]),
        ([0.5, 0.5], [nan, 0.0]),
        ([0.0, 0.0], [inf, -inf]),
        # A non-finite query component in the last place, where the entry is zero.
        ([1.0, 0.5, inf], [1.0, 0.0, 0.0]),
        ([1.0, 0.5, -inf], [1.0, 0.0, 0.0]),
        ([1.0, 0.5, nan], [1.0, 0.0, 0.0]),
        ([2.0, -3.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0]),
        # Finite products whose sum overflows.
        ([1e308, 1e308, 7.0, 7.0, 7.0], [1.0, 1.0, 0.0, 0.0, 0.0]),
        # The built-in sum's compensated result differs here from the correctly rounded math.fsum.
        ([2.0**53, 1e-16, -1e16, 5.0, -5.0, 0.5], [3.0, 0.3, 1e16, 0.0, 0.0, 0.0]),
        (
            [1e16, 3.0, -1e16, 1e-16, 1.0, 1e16, 9.0, 9.0, 9.0, 9.0],
            [1.0, 3.0, 1e16, 3.0, 0.3, 1e16, 0.0, 0.0, 0.0, 0.0],
        ),
    ]
    pairs += [
        ([float(i) for i in range(8)], [0.0] * 7 + [1.0]),
        (embed_text("hello", 1536), embed_text("hello world", 1536)),
    ]
    pairs += [(embed_text("catalog item 54 details"), embed_text("catalog item 0 details"))]
    return pairs


@pytest.mark.contract("SEMCACHE-THRESHOLD")
def test_sparse_scan_distance_has_the_dense_bits_for_hand_picked_vectors(monkeypatch):
    for query, entry in _hand_picked_pairs():
        # Two entries, so the scan takes the sparse path; the second is the same vector.
        operations = [("store", "p", entry, None, 60, 5), ("store", "p", list(entry), None, 60, 5)]
        for threshold in (2.0, -1.0, 1.0):
            operations.append(("lookup", "p", query, threshold, 60, None, None))
        operations.append(("lookup", "p", query, 0.0, 60, None, 0))
        _assert_same_as_dense_scan(operations, monkeypatch)
    cache = SemanticCache()
    zero = [0.0] * 8
    cache.store("p", zero, "zero", {}, ttl_seconds=60, max_entries=5)
    cache.store("p", list(zero), "zero again", {}, ttl_seconds=60, max_entries=5)
    found = cache.lookup("p", [1.0] * 8, score_threshold=1.0, ttl_seconds=60, prompt_text="q")
    # An all-zero entry is exactly 1.0 away as a float, and the first of equal entries wins.
    assert found is not None and type(found.distance) is float and found.distance == 1.0
    assert found.entry.prompt_text == "zero"


@pytest.mark.contract("SEMCACHE-THRESHOLD")
def test_a_dimension_mismatch_raises_where_the_dense_scan_did(monkeypatch):
    # Both sparse and finite, so only the dimension check sends the scan to the error.
    short, long = [0.0] * 7 + [1.0], [0.0] * 255 + [0.5]
    operations = [
        ("store", "p", short, None, 5, 10),
        ("store", "p", long, None, 5, 10),
        ("store", "p", short, "o", 5, 10),
        ("lookup", "p", long, 2.0, 5, None, None),
        ("advance", 3.0),
        ("store", "p", long, None, 5, 10),
        ("advance", 2.5),
        # The first two entries expire before the scan; the error still waits for the first mismatch.
        ("lookup", "p", short, 2.0, 5, None, None),
        ("lookup", "p", long, 2.0, 5, "o", None),
        ("lookup", "p", long, 2.0, 5, None, None),
    ]
    _assert_same_as_dense_scan(operations, monkeypatch)
    cache = SemanticCache()
    cache.store("p", long, "long", {}, ttl_seconds=60, max_entries=5)
    cache.store("p", short, "short", {}, ttl_seconds=60, max_entries=5)
    with pytest.raises(ValueError, match="^vectors must share dimensions$"):
        cache.lookup("p", long, score_threshold=2.0, ttl_seconds=60, prompt_text="q")
    assert (cache.lookups, cache.hits, cache.misses) == (1, 0, 0)


def test_a_sparse_entry_keeps_its_vector_and_only_its_non_zero_components():
    vector = [0.0, -0.0, 2.5, math.nan, 0.0, -1.0, 0.0, 0.0]
    support = semantic_cache_module._support(vector)
    assert support is not None and support.dimensions == 8
    assert _bits(list(support.values)) == _bits([2.5, math.nan, -1.0])
    assert _bits(list(support.pick([float(i) for i in range(8)]))) == _bits([2.0, 3.0, 5.0])
    one = semantic_cache_module._support([0.0, 4.0, 0.0])
    assert one is not None and one.pick([7.0, 8.0, 9.0]) == (8.0,)
    empty = semantic_cache_module._support([0.0] * 4)
    assert empty is not None and empty.values == () and empty.pick([1.0] * 4) == ()
    # Not a list of floats, or too dense to win: scanned whole.
    wholes: list[Any] = [[1.0] * 8, [0, 1.0], (0.0, 1.0), [], [True, 0.0]]
    for whole in wholes:
        assert semantic_cache_module._support(whole) is None
    cache = SemanticCache()
    cache.store("p", vector, "v", {}, ttl_seconds=60, max_entries=5)
    entry = cache._partitions["p"].entries[0]
    assert entry.vector is vector
    assert "support" not in repr(entry)


@pytest.mark.contract("SEMCACHE-THRESHOLD")
def test_the_same_prompt_is_a_hit_at_a_threshold_of_zero(make_client):
    # A vector's distance from itself is not always 0.0: it came out a rounding step either side, and one side missed.
    document = base_config()
    document["semantic_cache"]["score_threshold"] = 0.0
    client = make_client(document)
    for n in range(40):
        prompt = f"What is the capital of country number {n}, and why?"
        assert client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body(prompt)).headers["x-semantic-cache"] == "miss"
        again = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body(prompt))
        assert (again.headers["x-semantic-cache"], again.headers["x-semantic-cache-score"]) == ("hit", "0.000000")
    other = client.post(
        CHAT_PATH, headers=API_HEADERS, json=chat_body("What is the capital of country number 1, and why??")
    )
    assert other.headers["x-semantic-cache"] == "miss"
