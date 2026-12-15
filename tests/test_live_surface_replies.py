"""Every request recorded on 15 December 2026, sent to the simulator and compared with the live answer.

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
from scripts import live_replay
from scripts.live_replay import SURFACES
from tests.conftest import sse_data_events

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
    assert (len(SURFACES), len(RECORDED)) == (108, 208)
    assert live_replay.SEPARATE.keys() <= SURFACES.keys()
    assert not live_replay.SCHEMA.keys() & SURFACES.keys()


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
    headers = {name for name in refused.headers if name.startswith(("x-ratelimit", "retry", "x-ms-error"))}
    assert headers == live["headers"].keys() - {"content-type"}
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
