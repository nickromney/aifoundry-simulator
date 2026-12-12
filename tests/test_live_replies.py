"""The Responses API's shape, held to replies recorded from a live deployment.

tests/fixtures/live_responses.json holds gpt-6.1-terra's replies of 11
December 2026 (docs/LIVE-CAPTURE.md says how they were made). Each request is
sent to the simulator and the two answers must have the same status, the same
events and the same fields, apart from the gaps listed here. Headers are not
compared. The simulator's deployment serves the recorded model, so the model's
own parameter rules apply (app/model_rules.py). The replies came through a
gateway and a Foundry project's endpoint, so some gaps may be the project's:
docs/LIVE-COMPARISON-2026-12-11.md lists what still differs.
"""

from __future__ import annotations

import json
from itertools import groupby
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ADMIN_HEADERS, API_HEADERS, base_config, reasoning_config

LIVE: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "live_responses.json").read_text())

# Paths are written as in a response body; an event's ``response``, ``item`` and
# ``part`` are read as the response, an output item and a content part. A path
# covers the fields under it.
NOT_SIMULATED = {
    # Live only: the account's programmes, the project's agent, a cache setting and hosted tools' usage.
    *(f".{name}" for name in "access_programs agent_reference prompt_cache_retention tool_usage".split()),
    ".output.response_id",
    ".output.encrypted_content",
    ".output.phase",
    ".output.content.logprobs",
    ".obfuscation",
    ".usage.input_tokens_details.cache_write_tokens",
    ".content_filters.content_filter_raw",
    ".content_filters.content_filter_offsets",
    ".error.content_filters.content_filter_offsets",
    # A blocked prompt is never answered, so only a served response has these.
    ".content_filters.content_filter_results.protected_material_text",
    ".content_filters.content_filter_results.protected_material_code",
    ".error.request_id",
    ".error.additionalInfo.request_id",
}
# A project's JSON reply leaves these out; its stream and the account endpoint's reply send them, as the simulator
# does (tests/test_live_v1_replies.py holds their values).
STREAM_ONLY = {
    f".{name}"
    for name in (
        "store previous_response_id completed_at frequency_penalty max_tool_calls moderation presence_penalty"
        " prompt_cache_key safety_identifier user"
    ).split()
}
# Only the simulator sends these.
SIMULATOR_ONLY = {
    *STREAM_ONLY,
    ".output_text",
    ".conversation",
    ".name",  # on function_call_arguments.done, where the OpenAI client declares it
    *(
        f"{where}.content_filters.content_filter_results.{name}"
        for where in ("", ".error")
        for name in ("indirect_attack",)
    ),
}
# The caller's own JSON, sent back with defaults filled in, and reasoning, compared on its own.
NOT_COMPARED = {".tools", ".text.format.schema", ".text.format.strict", ".reasoning"}
EVENT_PARTS = {".response": "", ".item": ".output", ".part": ".output.content"}


COMPARED = ["default", "low", "incomplete", "partial", "schema", "tool", "unstored", "summary", "jailbreak"]
STREAMED = ["stream", "stream-incomplete", "tool-stream", "jailbreak-stream"]
# Parameters the model refuses, matched field for field.
REFUSED = ["temperature", "max-tokens", "effort-minimal"]


@pytest.fixture
def client(make_client):
    """A deployment of the model the replies were recorded from."""
    return make_client(reasoning_config())


def fields(value: Any, path: str = "") -> set[str]:
    """Every field path in a JSON value, as a response body would spell it."""
    if isinstance(value, list):
        return set().union(*(fields(item, path) for item in value))
    if not isinstance(value, dict):
        return set()
    found: set[str] = set()
    for key, item in value.items():
        child = EVENT_PARTS.get(f".{key}", f".{key}") if not path else f"{path}.{key}"
        found |= {child} | fields(item, child)
    return found


def without(paths: set[str], dropped: set[str]) -> set[str]:
    """``paths`` less those at or under one in ``dropped``."""
    return {path for path in paths if not any(path == d or path.startswith(f"{d}.") for d in dropped)}


def same_shape(live: Any, ours: Any) -> None:
    live_fields, our_fields = without(fields(live), NOT_COMPARED), without(fields(ours), NOT_COMPARED)
    assert without(live_fields, NOT_SIMULATED) - our_fields == set(), "live fields the simulator lacks"
    assert without(our_fields, SIMULATOR_ONLY) - live_fields == set(), "simulator fields the live reply lacks"


def ask(client, name: str):
    """Send a recorded request to the simulator as it was sent, but for the deployment's name."""
    request = {**LIVE[name]["request"], "model": "gpt-demo"}
    response = client.post("/openai/v1/responses", headers=API_HEADERS, json=request)
    assert response.status_code == LIVE[name]["status"], response.text
    return response


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
@pytest.mark.parametrize("name", COMPARED[:-1])
def test_answers_have_the_live_shape(client, name):
    live, ours = LIVE[name]["body"], ask(client, name).json()
    assert ours["status"] == live["status"] and ours["incomplete_details"] == live["incomplete_details"]
    # With no effort named the model's default is reported, and spent on the prompts the live model spent it on.
    assert [item["type"] for item in ours["output"]] == [item["type"] for item in live["output"]]
    assert ours["reasoning"] == live["reasoning"]
    assert bool(ours["usage"]["output_tokens_details"]["reasoning_tokens"]) == bool(
        live["usage"]["output_tokens_details"]["reasoning_tokens"]
    )
    # What the model reports for settings the request left out.
    for field in ("temperature", "top_p", "service_tier", "background", "top_logprobs", "truncation", "tool_choice"):
        assert ours[field] == live[field], field
    assert ours["text"]["verbosity"] == live["text"]["verbosity"]
    same_shape(live, ours)


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
@pytest.mark.parametrize("name", STREAMED)
def test_streams_have_the_live_events(client, name):
    live = LIVE[name]["events"]
    ours = [json.loads(line[6:]) for line in ask(client, name).text.splitlines() if line.startswith("data: {")]
    # The number of text pieces differs; everything else is event for event.
    ours, live = ([next(same) for _, same in groupby(events, key=lambda e: e["type"])] for events in (ours, live))
    assert [event["type"] for event in ours] == [event["type"] for event in live]
    for mine, theirs in zip(ours, live, strict=True):
        assert mine.get("output_index") == theirs.get("output_index")
        same_shape(theirs, mine)


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
@pytest.mark.parametrize("name", REFUSED)
def test_parameters_the_model_refuses_are_refused_as_live(client, name):
    live = {field: value for field, value in LIVE[name]["body"]["error"].items() if field != "request_id"}
    assert ask(client, name).json() == {"error": live}


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
def test_an_effort_nobody_knows_is_refused_for_the_same_field(client):
    # The project endpoint's own check answered this one (invalid_payload), so only what an account shares is held.
    live, ours = LIVE["bad-effort"]["body"]["error"], ask(client, "bad-effort").json()["error"]
    assert (
        (ours["type"], ours["param"]) == (live["type"], live["param"]) == ("invalid_request_error", "reasoning.effort")
    )


def test_the_listed_gaps_are_real(client):
    """Every listed path is in a recorded reply and not in the simulator's, or the other way round."""
    # The two 429s need a limited deployment, so they are compared in their own test.
    replayed = COMPARED + STREAMED + ["burst", "tokens"]
    recorded = set().union(*(fields(LIVE[name].get("body", LIVE[name].get("events"))) for name in replayed))
    ours: set[str] = set()
    for name in COMPARED + STREAMED:
        answer = ask(client, name)
        if name in STREAMED:
            ours |= fields([json.loads(line[6:]) for line in answer.text.splitlines() if line.startswith("data: {")])
        else:
            ours |= fields(answer.json())
    assert {gap for gap in NOT_SIMULATED if not without(recorded, {gap}) < recorded} == set(), "never recorded"
    assert {gap for gap in NOT_SIMULATED if not without(ours, {gap}) == ours} == set(), "now simulated"
    assert {extra for extra in SIMULATOR_ONLY if not without(ours, {extra}) < ours} == set(), "never sent"
    for extra in SIMULATOR_ONLY - STREAM_ONLY:
        assert without(recorded, {extra}) == recorded, extra


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
def test_a_blocked_prompt_is_an_error_but_streams_a_refusal(client):
    live, ours = LIVE["jailbreak"]["body"], ask(client, "jailbreak")
    same_shape(live, ours.json())
    assert "x-ms-error-code" not in ours.headers and "x-ms-error-code" not in LIVE["jailbreak"]["headers"]
    for field in ("message", "type", "param", "code", "innererror"):
        assert ours.json()["error"][field] == live["error"][field]

    streamed = ask(client, "jailbreak-stream")
    final, recorded = json.loads(streamed.text.split("data: ")[-1])["response"], LIVE["jailbreak-stream"]["events"][-1]
    for field in ("status", "incomplete_details"):
        assert final[field] == recorded["response"][field]
    assert final["output_text"] == recorded["response"]["output"][0]["content"][0]["text"]
    assert final["usage"]["total_tokens"] == recorded["response"]["usage"]["total_tokens"] == 0
    assert final["content_filters"][0]["blocked"] is True
    assert final["store"] is False
    # It is logged as a block, not a success, and cannot be continued from.
    log = client.get("/foundry/management/requests", headers=ADMIN_HEADERS).json()
    assert "content_filter" in json.dumps(log)
    chained = {"model": "gpt-demo", "input": "And?", "previous_response_id": final["id"]}
    assert client.post("/openai/v1/responses", headers=API_HEADERS, json=chained).status_code == 400


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
@pytest.mark.parametrize("name", ["burst", "tokens"])
def test_a_spent_limit_is_refused_in_the_live_shape(make_client, name):
    config = base_config()
    config["deployments"][0] |= {"requests_per_minute": 1, "tokens_per_minute": 10_000}
    client = make_client(config)
    body = {"model": "gpt-demo", "input": "Return pong."}
    if name == "tokens":
        # The recorded prompt, which the fixture holds only by its length: more than the limit, refused unrun.
        assert LIVE[name]["request"]["input"] == "<74400 characters>"
        body["input"] = "x" * 74_400
    else:
        assert client.post("/openai/v1/responses", headers=API_HEADERS, json=body).status_code == 200
    refused = client.post("/openai/v1/responses", headers=API_HEADERS, json=body)
    live = LIVE[name]
    if name == "tokens":
        assert refused.headers["x-ratelimit-remaining-tokens"] == live["headers"]["x-ratelimit-remaining-tokens"] == "0"
        assert client.get("/foundry/management/requests", headers=ADMIN_HEADERS).json()["summary"] != {}
    assert refused.status_code == live["status"] == 429
    same_shape(live["body"], refused.json())
    for field in ("code", "type"):
        assert refused.json()["error"][field] == live["body"]["error"][field]
    kind = "request" if name == "burst" else "token"
    for message in (refused.json()["error"]["message"], live["body"]["error"]["message"]):
        assert f"exceeded {kind} rate limit" in message
    assert int(refused.headers["retry-after"]) >= 1 and int(live["headers"]["retry-after"]) >= 1


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
@pytest.mark.parametrize("name", COMPARED + STREAMED)
def test_a_request_is_charged_what_live_charged_it(make_client, name):
    """Each was the first of its minute, so what is left says what it cost: tools, schema and answer cost nothing."""
    live = LIVE[name]["headers"]
    assert live["x-ratelimit-remaining-requests"] == "9"
    assert (
        ask(limited(make_client), name).headers["x-ratelimit-remaining-tokens"] == live["x-ratelimit-remaining-tokens"]
    )


REQUEST_HEADERS = [f"x-ratelimit-{name}-requests" for name in ("limit", "remaining", "reset", "renewalperiod")]


def limited(make_client):
    """A client with the live deployments' limits, on a clock that stands still."""
    config = reasoning_config()
    config["deployments"][0] |= {"requests_per_minute": 10, "tokens_per_minute": 10_000}
    config["deployments"][2] |= {"requests_per_minute": 6, "request_window_seconds": 10, "tokens_per_minute": 1000}
    client = make_client(config)
    client.app.state.foundry.rate_limits.clock = lambda: 1000.0
    return client


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
def test_the_request_limit_headers_are_the_live_ones(make_client):
    client = limited(make_client)
    answered = ask(client, "default")
    for header in REQUEST_HEADERS:
        assert answered.headers[header] == LIVE["default"]["headers"][header], header
    # Live gives one request back every six seconds: the eleventh at once is refused for six.
    for _ in range(9):
        assert ask(client, "default").status_code == 200
    refused = client.post("/openai/v1/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": "pong"})
    # The first request was charged a quarter of its prompt's characters, as live charged it.
    for header in ("x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens"):
        assert answered.headers[header] == LIVE["default"]["headers"][header], header
    # Every answer names the model it served; no refusal does.
    assert answered.headers["x-ms-served-model"] == LIVE["default"]["headers"]["x-ms-served-model"]
    assert "x-ms-served-model" not in refused.headers and "x-ms-served-model" not in LIVE["burst"]["headers"]
    live = LIVE["burst"]["headers"]
    for header in ("retry-after", *REQUEST_HEADERS):
        if header != "x-ratelimit-reset-requests":
            assert refused.headers[header] == live[header], header
    # Eleven requests' worth of six seconds; the live ten took a second to send.
    assert (refused.headers["x-ratelimit-reset-requests"], live["x-ratelimit-reset-requests"]) == ("66", "65")
