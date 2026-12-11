"""Reasoning effort on chat completions and Responses.

Effort buys a fixed number of reasoning tokens, spent before the answer and
counted towards the output limit, so a low limit leaves no answer at all.
"""

from __future__ import annotations

import json

import pytest

from tests.conftest import API_HEADERS, CHAT_PATH, chat_body

V1 = "/openai/v1"
WEATHER = {"type": "function", "name": "get_weather", "parameters": {"type": "object"}}
CALL_WEATHER = {"tools": [WEATHER], "tool_choice": "required"}


def respond(client, **body):
    return client.post(f"{V1}/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": "hello", **body})


def chat(client, prompt="hello", **extra):
    return client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body(prompt, **extra))


def events(response) -> list[dict]:
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]


def types(payload) -> list[str]:
    return [item["type"] for item in payload["output"]]


@pytest.mark.contract("V1-RESPONSES-REASONING")
def test_a_reasoning_response_puts_a_reasoning_item_before_the_answer(client):
    plain = respond(client).json()
    assert types(plain) == ["message"] and plain["reasoning"] is None

    body = respond(client, reasoning={"effort": "low"}).json()
    assert types(body) == ["reasoning", "message"] and body["status"] == "completed"
    item = body["output"][0]
    assert item["id"].startswith("rs_") and item["summary"] == [] and item["content"] == []
    # The same keys a live reply reports, and they can be sent back as they are.
    assert body["reasoning"] == {"effort": "low", "context": "all_turns", "mode": "standard", "summary": None}
    assert respond(client, reasoning=body["reasoning"]).json()["reasoning"] == body["reasoning"]
    assert body["output_text"] == body["output"][1]["content"][0]["text"] == plain["output_text"]
    usage = body["usage"]
    assert usage["output_tokens_details"] == {"reasoning_tokens": 48}
    assert usage["output_tokens"] == plain["usage"]["output_tokens"] + 48
    assert usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]

    called = respond(client, reasoning={"effort": "low"}, **CALL_WEATHER).json()
    assert types(called) == ["reasoning", "function_call"] and called["status"] == "completed"
    off = respond(client, reasoning={"effort": "none"}).json()
    assert types(off) == ["message"] and off["reasoning"]["effort"] == "none"
    assert off["usage"] == plain["usage"]
    for empty in (None, {}, {"effort": None, "summary": None}):
        assert respond(client, reasoning=empty).json()["reasoning"] is None


@pytest.mark.contract("V1-RESPONSES-REASONING")
@pytest.mark.parametrize("extra", [{}, CALL_WEATHER, {"text": {"format": {"type": "json_object"}}}])
@pytest.mark.parametrize("limit", [16, 48])
def test_reasoning_that_spends_the_limit_leaves_no_answer(client, limit, extra):
    """The shape a live gpt-6.1-terra deployment returned on 5 December 2026 at a limit of 16."""
    body = respond(client, reasoning={"effort": "low"}, max_output_tokens=limit, **extra).json()
    assert body["status"] == "incomplete" and body["incomplete_details"] == {"reason": "max_output_tokens"}
    assert types(body) == ["reasoning"] and body["output_text"] == "" and body["completed_at"] is None
    assert body["usage"]["output_tokens"] == body["usage"]["output_tokens_details"]["reasoning_tokens"] == limit


@pytest.mark.contract("V1-RESPONSES-REASONING")
def test_the_answer_gets_what_reasoning_left_of_the_limit(client):
    body = respond(client, reasoning={"effort": "low"}, max_output_tokens=54).json()
    assert types(body) == ["reasoning", "message"] and body["status"] == "incomplete"
    assert len(body["output_text"]) == 6 * 4 and body["usage"]["output_tokens"] == 54


@pytest.mark.contract("V1-RESPONSES-REASONING")
def test_reasoning_streams_as_its_own_output_item(client):
    seen = events(respond(client, reasoning={"effort": "low"}, stream=True))
    assert [event["sequence_number"] for event in seen] == list(range(len(seen)))
    assert [(event["type"], event["output_index"]) for event in seen[2:5]] == [
        ("response.output_item.added", 0),
        ("response.output_item.done", 0),
        ("response.output_item.added", 1),
    ]
    assert seen[2]["item"]["type"] == seen[3]["item"]["type"] == "reasoning"
    deltas = [event for event in seen if event["type"] == "response.output_text.delta"]
    assert {event["output_index"] for event in deltas} == {1}
    final = seen[-1]
    assert final["type"] == "response.completed"
    assert "".join(event["delta"] for event in deltas) == final["response"]["output_text"]

    cut = events(respond(client, reasoning={"effort": "low"}, max_output_tokens=16, stream=True))
    assert [event["type"] for event in cut] == [
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "response.output_item.done",
        "response.incomplete",
    ]


@pytest.mark.contract("V1-RESPONSES-REASONING")
def test_reasoning_items_survive_every_way_of_continuing(client):
    first = respond(client, input="My name is Ada.", reasoning={"effort": "low"}).json()
    plain = respond(client, input="My name is Ada.").json()

    def next_input_tokens(**body):
        answer = respond(client, **body)
        assert answer.status_code == 200, answer.text
        return answer.json()["usage"]["input_tokens"]

    # The earlier answer is in the next prompt; its reasoning is not.
    chained = next_input_tokens(input="And?", previous_response_id=first["id"])
    assert chained == next_input_tokens(input="And?", previous_response_id=plain["id"])
    # A client that keeps its own history sends the whole output back.
    history = [{"role": "user", "content": "My name is Ada."}, *first["output"], {"role": "user", "content": "And?"}]
    assert next_input_tokens(input=history) == chained

    conversation = client.post(f"{V1}/conversations", headers=API_HEADERS, json={}).json()["id"]
    respond(client, input="My name is Ada.", reasoning={"effort": "low"}, conversation=conversation)
    items = client.get(f"{V1}/conversations/{conversation}/items?order=asc", headers=API_HEADERS).json()["data"]
    assert [item["type"] for item in items] == ["message", "reasoning", "message"]
    assert next_input_tokens(input="And?", conversation=conversation) == chained

    # An answer that was all reasoning adds no turn.
    cut = respond(client, reasoning={"effort": "low"}, max_output_tokens=16).json()
    assert next_input_tokens(input="And?", previous_response_id=cut["id"]) < chained
    assert respond(client, input=[{"type": "reasoning", "summary": []}]).status_code == 400
    only_reasoning = respond(client, input=[first["output"][0]])
    assert only_reasoning.status_code == 400 and only_reasoning.json()["error"]["param"] == "input"


@pytest.mark.contract("V1-RESPONSES-REASONING")
def test_output_filter_blocks_the_message_after_the_reasoning(client):
    body = respond(client, input="[simulate:output-violence=6]", reasoning={"effort": "low"}).json()
    assert types(body) == ["reasoning", "message"]
    assert body["status"] == "incomplete" and body["incomplete_details"] == {"reason": "content_filter"}
    assert body["output_text"] == body["output"][1]["content"][0]["text"] == ""
    assert "status" not in body["output"][0]


@pytest.mark.contract("V1-RESPONSES-REASONING")
def test_reasoning_options_the_simulator_cannot_honour_are_refused(client):
    for field, value in (("summary", "auto"), ("context", "current_turn"), ("mode", "pro")):
        refused = respond(client, reasoning={"effort": "low", field: value})
        assert refused.status_code == 400
        error = refused.json()["error"]
        assert (error["code"], error["param"]) == ("parameter_not_supported", f"reasoning.{field}")
    for bad in ({"effort": "huge"}, {"effort": 1}, "low", [], False):
        assert respond(client, reasoning=bad).status_code == 400, bad
    assert respond(client, reasoning={"effort": "max"}).status_code == 200


@pytest.mark.contract("AOAI-CHAT-REASONING")
def test_chat_reasoning_counts_towards_the_completion(client):
    plain = chat(client).json()
    # Live usage always has the details; with no effort the simulator spends no reasoning.
    details = {"accepted_prediction_tokens": 0, "audio_tokens": 0, "rejected_prediction_tokens": 0}
    assert plain["usage"]["completion_tokens_details"] == {**details, "reasoning_tokens": 0}
    body = chat(client, reasoning_effort="medium").json()
    usage = body["usage"]
    assert usage["completion_tokens_details"] == {**details, "reasoning_tokens": 128}
    assert usage["completion_tokens"] == plain["usage"]["completion_tokens"] + 128
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    assert body["choices"][0]["message"] == plain["choices"][0]["message"]
    none = chat(client, reasoning_effort="none").json()["usage"]
    assert none == plain["usage"]

    cut = chat(client, "cut short", reasoning_effort="low", max_completion_tokens=40).json()
    assert cut["choices"][0]["finish_reason"] == "length" and cut["choices"][0]["message"]["content"] == ""
    assert cut["usage"]["completion_tokens"] == 40
    partial = chat(client, "cut short", reasoning_effort="low", max_completion_tokens=54).json()["choices"][0]
    assert partial["finish_reason"] == "length" and len(partial["message"]["content"]) == 6 * 4

    streamed = events(
        chat(client, "streamed", reasoning_effort="low", stream=True, stream_options={"include_usage": True})
    )
    assert streamed[-1]["usage"]["completion_tokens_details"]["reasoning_tokens"] == 48


@pytest.mark.contract("AOAI-CHAT-REASONING")
def test_chat_refuses_efforts_azure_does_not_take(client):
    for bad in ("max", "huge", 1, {"effort": "low"}):
        refused = chat(client, reasoning_effort=bad)
        assert refused.status_code == 400 and refused.json()["error"]["param"] == "reasoning_effort", bad
