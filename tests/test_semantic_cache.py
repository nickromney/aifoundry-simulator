from __future__ import annotations

import asyncio
import json
import math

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
