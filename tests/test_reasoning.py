"""Reasoning effort on chat completions and Responses.

Effort buys a fixed number of reasoning tokens, spent before the answer and
counted towards the output limit, so a low limit leaves no answer at all.
"""

from __future__ import annotations

import pytest

from tests.conftest import API_HEADERS, chat, chat_body, reasoning_config
from tests.conftest import sse_data_events as events

V1 = "/openai/v1"
PROJECT_V1 = "/api/projects/demo/openai/v1"  # Only a project serves conversations, as live.
WEATHER = {"type": "function", "name": "get_weather", "parameters": {"type": "object"}}
CALL_WEATHER = {"tools": [WEATHER], "tool_choice": "required"}


def respond(client, **body):
    return client.post(f"{V1}/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": "hello", **body})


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

    conversation = client.post(f"{PROJECT_V1}/conversations", headers=API_HEADERS, json={}).json()["id"]
    respond(client, input="My name is Ada.", reasoning={"effort": "low"}, conversation=conversation)
    items = client.get(f"{PROJECT_V1}/conversations/{conversation}/items?order=asc", headers=API_HEADERS).json()["data"]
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


@pytest.fixture
def reasoner(make_client):
    """gpt-demo serves a reasoning model (app/model_rules.py); gpt-nofilter still serves gpt-4o-mini."""
    return make_client(reasoning_config())


def error(response) -> dict:
    assert response.status_code == 400, response.text
    return response.json()["error"]


@pytest.mark.contract("V1-RESPONSES-REASONING")
def test_a_reasoning_model_has_its_own_responses_parameters(reasoner, make_client):
    # While it reasons any sampling setting is refused, the default included; at effort none each is taken.
    for field in ("temperature", "top_p"):
        assert error(respond(reasoner, **{field: 1}))["param"] == field
        assert error(respond(reasoner, reasoning={"effort": "low"}, **{field: 0.5}))["param"] == field
        assert respond(reasoner, reasoning={"effort": "none"}, **{field: 0.5}).status_code == 200
    assert error(respond(reasoner, max_tokens=None))["code"] == "unknown_parameter"
    # Only "auto" is taken for a summary; it is reported as the model's choice and summarises nothing.
    summarised = respond(reasoner, reasoning={"effort": "low", "summary": "auto"}).json()
    assert summarised["reasoning"]["summary"] == "detailed" and summarised["output"][0]["summary"] == []
    assert respond(reasoner, reasoning={"summary": "auto"}).json()["reasoning"]["effort"] == "medium"
    assert error(respond(reasoner, reasoning={"effort": "low", "summary": "concise"}))["param"] == "reasoning.summary"
    for effort in ("none", "low", "medium", "high", "xhigh", "max"):
        assert respond(reasoner, reasoning={"effort": effort}).status_code == 200, effort
    for bad in ({"effort": "huge"}, {"effort": ["minimal"]}, "minimal"):
        assert error(respond(reasoner, reasoning=bad))["code"] is None, bad

    # The message names the deployment's own model version when it has one.
    config = reasoning_config()
    config["deployments"][0]["model_version"] = "2027-01-01"
    refused = error(respond(make_client(config), reasoning={"effort": "minimal"}))
    assert "'gpt-6.1-terra-2027-01-01' model" in refused["message"]


@pytest.mark.contract("AOAI-CHAT-REASONING")
def test_a_reasoning_model_has_its_own_chat_parameters(reasoner):
    assert chat(reasoner, temperature=1, max_completion_tokens=400, max_tokens=None).status_code == 200
    assert "does not support 0 with" in error(chat(reasoner, temperature=0))["message"]
    assert error(chat(reasoner, temperature="warm"))["code"] is None
    assert chat(reasoner, top_p=1).status_code == 200
    assert error(chat(reasoner, top_p=0.5))["param"] == "top_p"
    assert chat(reasoner, temperature=0, top_p=0.5, reasoning_effort="none").status_code == 200
    # "max" is refused like "minimal": the recorded list of what chat takes ends at xhigh.
    refused = error(chat(reasoner, reasoning_effort="max"))
    assert refused["code"] == "unsupported_value" and refused["message"].endswith("'high', and 'xhigh'.")
    assert error(chat(reasoner, reasoning_effort="huge"))["code"] is None

    weather = {"type": "function", "function": {"name": "get_weather"}}
    for effort in ("low", "xhigh"):
        refused = error(chat(reasoner, tools=[weather], reasoning_effort=effort))
        assert (refused["param"], refused["code"]) == ("reasoning_effort", None)
    assert chat(reasoner, tools=[], reasoning_effort="low").status_code == 200
    assert chat(reasoner, tools=[weather], reasoning_effort="none").status_code == 200
    # The default effort is not none, so tools need none named.
    for unnamed in ({}, {"reasoning_effort": None}):
        assert error(chat(reasoner, tools=[weather], **unnamed))["param"] == "reasoning_effort"
    assert error(chat(reasoner, tools=[weather], reasoning_effort=0))["message"].startswith("'reasoning_effort' must")
    # The v1 and Model Inference routes have the same rules.
    v1 = {"model": "gpt-demo", **chat_body("hello", max_tokens=8)}
    assert error(reasoner.post(f"{V1}/chat/completions", headers=API_HEADERS, json=v1))["param"] == "max_tokens"
    inference = reasoner.post("/models/chat/completions?api-version=2024-05-01-preview", headers=API_HEADERS, json=v1)
    assert error(inference)["param"] == "max_tokens"


@pytest.mark.contract("V1-RESPONSES-REASONING")
def test_a_reasoning_model_reasons_by_default_when_asked_a_question(reasoner):
    """The default effort is always reported; its tokens are spent on a question that calls no tool."""
    default = {"effort": "medium", "context": "all_turns", "mode": "standard", "summary": None}
    told = respond(reasoner, input="Return pong.").json()
    assert told["reasoning"] == default and types(told) == ["message"]
    assert told["usage"]["output_tokens_details"] == {"reasoning_tokens": 0}

    asked = respond(reasoner, input="Is 221 prime?").json()
    assert asked["reasoning"] == default and types(asked) == ["reasoning", "message"]
    assert asked["usage"]["output_tokens_details"] == {"reasoning_tokens": 128}
    # Only the last user message counts, and an instruction is not one.
    turns = [{"role": "user", "content": "Is 221 prime?"}, {"role": "user", "content": "Return pong."}]
    assert types(respond(reasoner, input=turns, instructions="Why?").json()) == ["message"]
    cut = respond(reasoner, input="Is 221 prime?", max_output_tokens=16).json()
    assert types(cut) == ["reasoning"] and cut["status"] == "incomplete"

    called = respond(reasoner, input="Weather in Leeds?", **CALL_WEATHER).json()
    assert called["reasoning"] == default and types(called) == ["function_call"]
    # A named effort is spent whatever the prompt, and none means none.
    assert types(respond(reasoner, input="Return pong.", reasoning={"effort": "low"}).json()) == [
        "reasoning",
        "message",
    ]
    off = respond(reasoner, input="Is 221 prime?", reasoning={"effort": "none"}).json()
    assert types(off) == ["message"] and off["reasoning"]["effort"] == "none"
    streamed = events(respond(reasoner, input="Return pong.", stream=True))
    assert streamed[-1]["response"]["reasoning"] == default
    assert "reasoning" not in {event.get("item", {}).get("type") for event in streamed}


@pytest.mark.contract("AOAI-CHAT-REASONING")
def test_a_reasoning_model_reasons_by_default_on_chat(reasoner):
    def reasoning_tokens(prompt, **extra):
        return chat(reasoner, prompt, **extra).json()["usage"]["completion_tokens_details"]["reasoning_tokens"]

    assert reasoning_tokens("Return pong.") == 0
    assert reasoning_tokens("Is 221 prime?") == 128
    assert reasoning_tokens("Is 221 prime?", reasoning_effort="none") == 0
    assert reasoning_tokens("Is 221 prime?", reasoning_effort="low") == 48
    cut = chat(reasoner, "Is 221 prime?", max_completion_tokens=16).json()["choices"][0]
    assert (cut["finish_reason"], cut["message"]["content"]) == ("length", "")
    # The Model Inference route reasons by default too.
    inference = {"model": "gpt-demo", **chat_body("Is 221 prime?")}
    answer = reasoner.post(
        "/models/chat/completions?api-version=2024-05-01-preview", headers=API_HEADERS, json=inference
    )
    assert answer.json()["usage"]["completion_tokens_details"]["reasoning_tokens"] == 128


@pytest.mark.contract("AOAI-CHAT-REASONING")
def test_another_model_keeps_every_parameter(reasoner):
    """The rules belong to the model: a gpt-4o-mini deployment beside the reasoning one is as it was."""
    plain = {"model": "gpt-nofilter", "input": "hello"}
    for extra in ({"temperature": 0.2}, {"reasoning": {"effort": "minimal"}}):
        assert reasoner.post(f"{V1}/responses", headers=API_HEADERS, json={**plain, **extra}).status_code == 200
    for extra in ({"max_tokens": 8}, {"reasoning": {"effort": "low", "summary": "auto"}}):
        refused = error(reasoner.post(f"{V1}/responses", headers=API_HEADERS, json={**plain, **extra}))
        assert refused["code"] == ("unknown_parameter" if "max_tokens" in extra else "parameter_not_supported")
    weather = {"type": "function", "function": {"name": "get_weather"}}
    for extra in (
        {"max_tokens": 8},
        {"temperature": 0.2},
        {"reasoning_effort": "minimal"},
        {"tools": [weather], "reasoning_effort": "low"},
    ):
        body = {"model": "gpt-nofilter", **chat_body("hello", **extra)}
        assert reasoner.post(f"{V1}/chat/completions", headers=API_HEADERS, json=body).status_code == 200, extra
    # And it has no default effort: a question is answered without reasoning.
    asked = reasoner.post(f"{V1}/responses", headers=API_HEADERS, json={**plain, "input": "Is 221 prime?"}).json()
    assert asked["reasoning"] is None and types(asked) == ["message"]


@pytest.mark.contract("V1-RESPONSES-REASONING-ITEMS")
def test_a_reasoning_item_the_simulator_did_not_make_is_refused(client):
    """Worded as live refused an id it never made. Live took back each item it had made, stored or not."""
    ask = {"role": "user", "content": "And?"}

    def replay(item, **extra):
        return respond(client, input=[ask, item, ask], **extra)

    made_up = {"type": "reasoning", "id": "rs_doesnotexist", "summary": []}
    for extra in ({"store": False}, {}, {"stream": True}):
        refused = error(replay(made_up, **extra))
        assert (refused["param"], refused["code"]) == ("input", None)
        assert refused["message"].startswith("Item with id 'rs_doesnotexist' not found.")
        assert ("`store` is set to false" in refused["message"]) == (extra.get("store") is False)
    # Its reasoning is in the item itself, which is how a client that stores nothing sends it back.
    assert replay({**made_up, "encrypted_content": "gAAAA"}).status_code == 200
    for empty in ("", None, 5):
        assert error(replay({**made_up, "encrypted_content": empty}))["param"] == "input"

    def bare(answer):
        return {name: value for name, value in answer["output"][0].items() if name != "encrypted_content"}

    stored = respond(client, reasoning={"effort": "low"}).json()
    assert replay(bare(stored), store=False).status_code == 200
    assert client.delete(f"{V1}/responses/{stored['id']}", headers=API_HEADERS).status_code == 200
    # It was made here, which is all live asked of the three it took back; none of those had been deleted.
    assert replay(bare(stored)).status_code == 200
    unstored = respond(client, reasoning={"effort": "low"}, store=False).json()
    for extra in ({"store": False}, {}):
        assert replay(bare(unstored), **extra).status_code == 200
    assert (
        client.post(
            f"{PROJECT_V1}/responses",
            headers=API_HEADERS,
            json={"model": "gpt-demo", "input": [bare(unstored), ask], "store": False},
        ).status_code
        == 200
    )
    # Whole, it carries what it needs, as live's do whether or not the request asked for it.
    assert replay(unstored["output"][0], store=False).status_code == 200
    asked = respond(client, reasoning={"effort": "low"}, include=["reasoning.encrypted_content"]).json()
    assert asked["output"][0].keys() == unstored["output"][0].keys()
