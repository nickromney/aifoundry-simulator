"""Every request recorded on 15 and 17 December 2026, sent to the simulator and compared with the live answer.

scripts/live_replay.py holds the comparison, which ``make replay`` repeats
against the built image. The tests after the first cover what one request
cannot show: a budget that has to cut something, a spent limit, a stream.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.main import create_app
from app.response_store import EMPTY
from scripts import live_replay
from scripts.live_replay import LAST, REFUSALS, ROUTES, SURFACES
from tests.conftest import sse_data_events
from tests.test_live_replies import assert_same_header_names

RECORDED = live_replay.recorded()


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    path = tmp_path_factory.mktemp("replay") / "foundry.json"
    path.write_text(json.dumps(live_replay.config()))
    return TestClient(create_app(path))


@pytest.fixture(scope="module")
def paging_ids(client):
    return live_replay.paging_ids(client)


def test_the_recording_is_whole():
    assert (len(SURFACES), len(ROUTES), len(LAST), len(REFUSALS), len(RECORDED)) == (108, 87, 9, 175, 404)
    left_out = live_replay.SEPARATE.keys() | live_replay.STILL_DIFFERENT.keys()
    assert left_out <= SURFACES.keys() | ROUTES.keys() | LAST.keys() | REFUSALS.keys()
    names = [*live_replay.SCHEMA, *SURFACES, *ROUTES, *LAST, *REFUSALS]
    assert len(names) == len(set(names))


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE", "V1-PROJECT-ENDPOINT")
@pytest.mark.parametrize("name", sorted(RECORDED))
def test_a_recorded_request_is_answered_as_live(client, paging_ids, name):
    problem = live_replay.difference(client, name, RECORDED[name], paging_ids)
    assert problem is None, problem


def longer(seen: dict[str, Any]) -> dict[str, Any]:
    """The request with property names long enough that the simulator's smallest answer passes the budget too."""
    return {**seen, "request": json.loads(json.dumps(seen["request"]).replace("title", "title" * 20))}


@pytest.mark.parametrize("name", sorted(name for name in SURFACES if name.startswith("3-cut-stream-")))
def test_a_stream_the_budget_cuts_ends_as_live(client, name):
    seen = SURFACES[name]
    events = sse_data_events(live_replay.send(client, name, longer(seen)))
    if "choices" in seen["events"][-1]:
        for found in (events, seen["events"]):
            last = next(event for event in reversed(found) if event["choices"])
            assert (last["choices"][0]["finish_reason"], last["choices"][0]["delta"]) == ("length", {})
        return
    live = seen["events"]
    # The closing events, and what each says of the item it closes.
    closing = {"response.output_text.done": 4, "response.function_call_arguments.done": 3}
    count = next(n for kind, n in closing.items() if any(event["type"] == kind for event in live))
    assert [event["type"] for event in events[-count:]] == [event["type"] for event in live[-count:]]
    assert events[-2]["item"]["status"] == live[-2]["item"]["status"] == "incomplete"
    ours, theirs = events[-1]["response"], live[-1]["response"]
    for field in ("status", "incomplete_details", "completed_at"):
        assert ours[field] == theirs[field]


def test_a_stored_response_the_budget_cut_is_read_back_cut(client):
    live = SURFACES["4p-stored-cut"]["body"]
    stream = live_replay.send(
        client, "3-cut-stream-responses-format", longer(SURFACES["3-cut-stream-responses-format"])
    )
    made = sse_data_events(stream)[-1]["response"]
    stored = live_replay.send(client, "4p-stored-cut", SURFACES["4p-stored-cut"], f"/responses/{made['id']}").json()
    assert stored["status"] == live["status"] == "incomplete"
    assert stored["incomplete_details"] == live["incomplete_details"]
    assert [(item["type"], item["status"]) for item in stored["output"]] == [
        (item["type"], item["status"]) for item in live["output"]
    ]


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
def test_a_project_stream_reports_no_tool_choice(client):
    for place, expected in (("account", "auto"), ("project", None)):
        name = f"4-stream-tools-{place}"
        for events in (SURFACES[name]["events"], sse_data_events(live_replay.send(client, name, SURFACES[name]))):
            assert events[-1]["response"]["tool_choice"] == expected
    # A choice the request made is reported on both.
    seen = SURFACES["4-stream-tools-project"]
    chosen = {**seen, "request": {**seen["request"], "tool_choice": "none"}}
    assert sse_data_events(live_replay.send(client, "4", chosen))[-1]["response"]["tool_choice"] == "none"


def test_a_spent_embeddings_limit_is_refused_in_the_live_shape(tmp_path):
    document = live_replay.config()
    document["deployments"][2]["tokens_per_minute"] = 1000
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(document))
    live = SURFACES["5e-too-many"]
    sent = {**live, "request": {**live["request"], "input": ["word " * 4] * 2049}}
    refused = live_replay.send(TestClient(create_app(path)), "5e-too-many", sent)
    assert refused.status_code == live["status"] == 429
    ours, theirs = refused.json()["error"], live["body"]["error"]
    assert ours.keys() == theirs.keys() and ours["code"] == theirs["code"]
    # Live also names the region, the pricing tier and where to ask for more.
    assert ours["message"].split(".")[0] in theirs["message"].replace(
        " in region have exceeded the call rate limit for your current AIServices S0 pricing tier",
        " have exceeded the call rate limit",
    )
    assert_same_header_names(live["headers"], refused.headers)
    assert refused.headers["x-ratelimit-limit-tokens"] == live["headers"]["x-ratelimit-limit-tokens"]


@pytest.mark.parametrize(
    ("extra", "least"),
    [
        ({}, 2),
        ({"response_format": {"type": "json_object"}}, 2),
        ({"response_format": SURFACES["3-budget-8-chat-format"]["request"]["response_format"]}, 5),
        ({key: SURFACES["3-budget-12-chat-tool"]["request"][key] for key in ("tools", "tool_choice")}, 9),
    ],
    ids=["text", "json-object", "schema", "call"],
)
def test_the_smallest_chat_budget_answered_is_one_more_than_live_refused(client, extra, least):
    for field in ("max_completion_tokens",):
        for budget, status in ((least - 1, 400), (least, 200)):
            body = {"model": "gpt-6.1-terra", "messages": [{"role": "user", "content": "Go."}], field: budget}
            seen = {"path": "/chat/completions", "request": {**body, "reasoning_effort": "none", **extra}}
            assert live_replay.send(client, "budget", seen).status_code == status, budget


# Chat replies that were the first of their minute, so what is left says what the request was charged.
CHARGED = sorted(
    name
    for name, seen in RECORDED.items()
    if seen["path"].endswith("/chat/completions")
    and seen["status"] == 200
    and seen["headers"].get("x-ratelimit-remaining-requests") == "9"
)


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
def test_a_chat_request_is_charged_for_its_messages_tools_and_schema(tmp_path):
    """Live charged the model's own count of the prompt. The simulator has no tokenizer, so it comes close."""
    document = live_replay.config()
    for deployment in document["deployments"]:
        deployment["tokens_per_minute"] = 10_000
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(document))
    assert len(CHARGED) > 20
    for name in CHARGED:
        answered = live_replay.send(TestClient(create_app(path)), name, RECORDED[name])
        left = [int(h["x-ratelimit-remaining-tokens"]) for h in (answered.headers, RECORDED[name]["headers"])]
        assert abs(left[0] - left[1]) <= 8, (name, left)


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
def test_a_response_that_continues_another_is_charged_for_the_turns_before_it(tmp_path):
    document = live_replay.config()
    document["deployments"][0]["tokens_per_minute"] = 10_000
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(document))

    def charged(name, previous=None, answer="pong"):
        """A fresh limit for each request, as live's minute had passed; ``previous`` is stored with live's answer."""
        app = create_app(path)
        request = dict(ROUTES[name]["request"])
        if previous is not None:
            context = EMPTY.extend([{"role": "user", "content": previous}, {"role": "assistant", "content": answer}])
            app.state.foundry.responses.put({"id": "resp_before"}, [], context)
            request["previous_response_id"] = "resp_before"
        answered = live_replay.send(TestClient(app), name, {**ROUTES[name], "request": request})
        assert answered.status_code == 200, answered.text
        return 10_000 - int(answered.headers["x-ratelimit-remaining-tokens"])

    def live(name):
        return 10_000 - int(ROUTES[name]["headers"]["x-ratelimit-remaining-tokens"])

    first = ROUTES["8-turn-first"]["request"]["input"]
    assert charged("8-turn-first") == live("8-turn-first") == 975
    assert charged("8-turn-second", first) == live("8-turn-second") == 979


@pytest.mark.contract("V1-CONVERSATIONS")
def test_a_response_in_a_conversation_is_charged_for_its_items(tmp_path):
    document = live_replay.config()
    document["deployments"][0]["tokens_per_minute"] = 10_000
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(document))
    client = TestClient(create_app(path))
    headers = {"api-key": live_replay.KEY}
    items = {"items": [{"role": "user", "content": "a" * 400}]}
    made = client.post("/api/projects/demo/openai/v1/conversations", headers=headers, json=items).json()["id"]
    for named in (made, {"id": made}):
        body = {"model": "gpt-6.1-terra", "input": "Go on", "conversation": named, "store": False}
        answered = client.post("/openai/v1/responses", headers=headers, json=body)
        assert answered.status_code == 200
    left = int(answered.headers["x-ratelimit-remaining-tokens"])
    # The first answer is in the conversation too when the second is charged.
    assert 10_000 - left > 2 * (405 // 4)


@pytest.mark.contract("LANG-PII-ANALYZE")
@pytest.mark.parametrize("name", sorted(name for name in LAST if "9-language" in name and LAST[name]["status"] == 200))
def test_a_document_without_a_date_is_redacted_as_live(client, name):
    """Options an early version ignores, and one number for a repeated value."""
    request, live = LAST[name]["request"], LAST[name]["body"]["results"]["documents"][0]
    first = {**request, "analysisInput": {"documents": request["analysisInput"]["documents"][:1]}}
    seen = {**LAST[name], "request": first}
    seen["body"] = {**seen["body"], "results": {**seen["body"]["results"], "documents": [live]}}
    problem = live_replay.difference(client, name, seen, {})
    assert problem is None, problem


def test_a_document_numbers_its_masks_from_one(client):
    """Live gave one address the number 2 in both documents, by the order within each."""
    live = LAST["9-language-repeated"]
    assert [d["redactedText"] for d in live["body"]["results"]["documents"]] == [
        "Write to [EMAIL-1], [EMAIL-2], then [EMAIL-1] again.",
        "[DATEANDTIME-1] [EMAIL-2] and [EMAIL-3].",
    ]
    ours = live_replay.send(client, "9", live).json()["results"]["documents"]
    assert ours[1]["redactedText"] == "Now [EMAIL-1] and [EMAIL-2]."


def test_a_negative_limit_is_refused_as_live(client, paging_ids):
    seen = ROUTES["8-items-limit-negative"]
    made = next(iter(paging_ids.values()))
    refused = live_replay.send(client, "8-items-limit-negative", seen, f"/responses/{made}/input_items?limit=-1")
    assert (refused.status_code, refused.json()) == (seen["status"], seen["body"])
