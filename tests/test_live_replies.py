"""The Responses API's shape, held to replies recorded from a live deployment.

tests/fixtures/live_responses.json holds gpt-6.1-terra's replies of 11
December 2026 (docs/LIVE-CAPTURE.md says how they were made). Each request is
sent to the simulator, under the project prefix the replies came through, and
the two answers must have the same status, the same events and the same
fields, with the same JSON kinds at the same array positions, apart from the
gaps listed here. Streams are compared event for event, with only consecutive
delta pieces of one item and index collapsed, and each must end once, number
its events without a gap and rebuild the text it sends. Rate headers are
compared where a limited deployment answers. The simulator's deployment serves the recorded model, so the model's
own parameter rules apply (app/model_rules.py). The replies came through a
gateway and a Foundry project's endpoint, so some gaps may be the project's:
docs/LIVE-COMPARISON-2026-12-11.md lists what still differs.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

from app import errors
from app.main import ProjectEndpointAlias
from app.responses import _validate_responses_body, response_input_entries
from scripts import live_fixture
from scripts.live_fixture import KEPT_HEADERS, clean
from tests.conftest import ADMIN_HEADERS, API_HEADERS, base_config, reasoning_config, sse_data_events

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
# Where a recorded value and the simulator's may be of different JSON kinds, and why. The field is still
# required on both sides; only its kind is not compared.
PROJECT_STREAM_KIND_GAPS = {
    # The project's streams (no tools declared) sent tool_choice null, while its JSON replies and the account
    # endpoint's stream (tests/test_live_v1_replies.py) sent "auto". The simulator follows the account endpoint.
    ".tool_choice": "project streams sent null without tools; the account stream and every JSON reply sent 'auto'",
}
# Headers the recorded replies carried that the simulator never sends.
HEADERS_NOT_SIMULATED = {"openai-processing-ms": "the live service's own timing"}
# The project endpoint the recordings were made through; any project name reaches the one resource.
PROJECT = "/api/projects/demo"
TERMINAL = {"response.completed", "response.incomplete", "response.failed"}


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


def json_kind(value: Any) -> str:
    """The JSON kind of a value: integers and floats are both numbers, and booleans are not."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    return {str: "string", list: "array", dict: "object"}[type(value)]


def under(path: str, paths: Any) -> bool:
    return any(path == p or path.startswith(f"{p}.") for p in paths)


def shape_differences(  # noqa: PLR0913 - each set is one kind of listed gap
    live: Any,
    ours: Any,
    *,
    live_only: Any = frozenset(NOT_SIMULATED),
    ours_only: Any = frozenset(SIMULATOR_ONLY),
    skipped: Any = frozenset(NOT_COMPARED),
    kind_gaps: Any = frozenset(),
    path: str = "",
    where: str = "",
) -> list[str]:
    """Where two JSON values differ in shape: a field on one side only, another kind, or another array length.

    ``path`` spells a field as a response body would (see ``fields``), for the gap lists; ``where`` is the
    position, array indexes included, for the message. Values themselves are not compared.
    """
    gaps = {"live_only": live_only, "ours_only": ours_only, "skipped": skipped, "kind_gaps": kind_gaps}
    if json_kind(live) != json_kind(ours):
        return [] if under(path, kind_gaps) else [f"{where or '.'}: {json_kind(live)} live, {json_kind(ours)} ours"]
    found: list[str] = []
    if isinstance(live, dict):
        for key in sorted(live.keys() | ours.keys()):
            child, at = EVENT_PARTS.get(f".{key}", f".{key}") if not path else f"{path}.{key}", f"{where}.{key}"
            if under(child, skipped):
                continue
            if key not in ours:
                found += [] if under(child, live_only) else [f"{at}: only live"]
            elif key not in live:
                found += [] if under(child, ours_only) else [f"{at}: only ours"]
            else:
                found += shape_differences(live[key], ours[key], **gaps, path=child, where=at)
    elif isinstance(live, list):
        if len(live) != len(ours):
            found.append(f"{where}: {len(live)} items live, {len(ours)} ours")
        for index, (theirs, mine) in enumerate(zip(live, ours, strict=False)):
            found += shape_differences(theirs, mine, **gaps, path=path, where=f"{where}[{index}]")
    return found


def same_shape(live: Any, ours: Any, kind_gaps: Any = frozenset()) -> None:
    differences = shape_differences(live, ours, kind_gaps=kind_gaps)
    assert differences == [], differences


def header_names(headers: Any) -> set[str]:
    """The names of the headers the capture kept, as sent."""
    return {name.lower() for name in headers if KEPT_HEADERS.fullmatch(name.lower())}


def assert_same_header_names(live: dict[str, str], ours: Any) -> None:
    assert header_names(ours) == header_names(live) - HEADERS_NOT_SIMULATED.keys()


def run_key(event: dict[str, Any]) -> tuple[Any, ...] | None:
    """What makes a delta one piece of a run: its type, item and index. Other events are never collapsed."""
    if not event.get("type", "").endswith(".delta"):
        return None
    return tuple(event.get(field) for field in ("type", "output_index", "item_id", "content_index", "summary_index"))


def stream_runs(events: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Events in order, with consecutive delta pieces of the same item and index together."""
    runs: list[list[dict[str, Any]]] = []
    for event in events:
        key = run_key(event)
        if key is not None and runs and run_key(runs[-1][-1]) == key:
            runs[-1].append(event)
        else:
            runs.append([event])
    return runs


def stream_problems(events: list[dict[str, Any]]) -> list[str]:  # noqa: C901 - one check per stream rule
    """What is wrong with one Responses stream on its own: order, numbering, identity and the text it rebuilds."""
    if not events:
        return ["no events"]
    found: list[str] = []
    if events[0]["type"] != "response.created":
        found.append(f"opens with {events[0]['type']}")
    numbers = [event.get("sequence_number") for event in events]
    if numbers != list(range(len(events))):
        found.append(f"sequence numbers {numbers}")
    ends = [index for index, event in enumerate(events) if event["type"] in TERMINAL]
    if ends != [len(events) - 1]:
        found.append(f"terminal events at {ends} of {len(events)}")
    responses = [event["response"] for event in events if "response" in event]
    if len({response["id"] for response in responses}) != 1:
        found.append("more than one response id")
    final = responses[-1] if responses else {"output": []}
    items: dict[Any, dict[str, Any]] = {}
    texts: dict[Any, str] = {}
    arguments: dict[Any, str] = {}
    for event in events:
        index = event.get("output_index")
        if event["type"] == "response.output_item.added":
            items[index] = event["item"]
        elif "item_id" in event and event["item_id"] != items.get(index, {}).get("id"):
            found.append(f"{event['type']} names item {event['item_id']} at output {index}")
        if event["type"] == "response.output_item.done" and event["item"]["id"] != items.get(index, {}).get("id"):
            found.append(f"output {index} done with another id")
        if event["type"] == "response.output_text.delta":
            key = (index, event["content_index"])
            texts[key] = texts.get(key, "") + event["delta"]
        if event["type"] == "response.output_text.done" and event["text"] != texts.get((index, event["content_index"])):
            found.append(f"output {index} text is not its pieces")
        if event["type"] == "response.content_part.done" and event["part"].get("text") != texts.get(
            (index, event["content_index"])
        ):
            found.append(f"output {index} part is not its pieces")
        if event["type"] == "response.function_call_arguments.delta":
            arguments[index] = arguments.get(index, "") + event["delta"]
        if event["type"] == "response.function_call_arguments.done" and event["arguments"] != arguments.get(index):
            found.append(f"output {index} arguments are not their pieces")
    output = final.get("output") or []
    if [item["id"] for item in output] != [items[index]["id"] for index in sorted(items)]:
        found.append("final output is not the items the stream added")
    for (index, part), text in texts.items():
        if index < len(output) and output[index]["content"][part]["text"] != text:
            found.append(f"final output {index} text is not its pieces")
    for index, joined in arguments.items():
        if index < len(output) and output[index]["arguments"] != joined:
            found.append(f"final output {index} arguments are not their pieces")
    return found


def stream_differences(
    live: list[dict[str, Any]], ours: list[dict[str, Any]], kind_gaps: Any = frozenset()
) -> list[str]:
    """How two Responses streams differ, allowing only the number of pieces in a run of deltas."""
    found = [f"live {problem}" for problem in stream_problems(live)]
    found += [f"ours {problem}" for problem in stream_problems(ours)]
    live_runs, our_runs = stream_runs(live), stream_runs(ours)
    if [run[0]["type"] for run in live_runs] != [run[0]["type"] for run in our_runs]:
        return [*found, f"events {[r[0]['type'] for r in live_runs]} live, {[r[0]['type'] for r in our_runs]} ours"]
    for theirs, mine in zip(live_runs, our_runs, strict=True):
        for field in ("output_index", "content_index", "summary_index"):
            if theirs[0].get(field) != mine[0].get(field):
                found.append(f"{theirs[0]['type']}: {field} {theirs[0].get(field)} live, {mine[0].get(field)} ours")
        # Each piece of a run is held to the other side's first piece, both ways round.
        for event in mine:
            found += shape_differences(theirs[0], event, kind_gaps=kind_gaps, where=event["type"])
        for event in theirs[1:]:
            found += shape_differences(event, mine[0], kind_gaps=kind_gaps, where=event["type"])
    if live[-1].get("response", {}).get("status") != ours[-1].get("response", {}).get("status"):
        found.append("the streams end in different states")
    return found


def sse_events(text: str) -> list[tuple[str | None, str]]:
    """Each server-sent event as its ``event:`` label and its ``data:``, in order."""
    found = []
    for block in text.split("\n\n"):
        lines = [line for line in block.splitlines() if line]
        if not lines:
            continue
        label = next((line[7:] for line in lines if line.startswith("event: ")), None)
        found.append((label, "\n".join(line[6:] for line in lines if line.startswith("data: "))))
    return found


def assert_responses_framing(text: str) -> list[dict[str, Any]]:
    """A Responses stream as live framed one: every event labelled with its JSON type, and no [DONE]."""
    framed = sse_events(text)
    assert all(data != "[DONE]" for _, data in framed)
    events = [json.loads(data) for _, data in framed]
    assert [label for label, _ in framed] == [event["type"] for event in events]
    return events


def ask(client, name: str, prefix: str = PROJECT):
    """Send a recorded request to the simulator as it was sent, but for the deployment's name.

    The replies were recorded through a project endpoint, so they are replayed through one.
    """
    request = {**LIVE[name]["request"], "model": "gpt-demo"}
    response = client.post(f"{prefix}/openai/v1/responses", headers=API_HEADERS, json=request)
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
    ours = assert_responses_framing(ask(client, name).text)
    # The number of pieces in a run of deltas differs; everything else is event for event.
    differences = stream_differences(LIVE[name]["events"], ours, kind_gaps=PROJECT_STREAM_KIND_GAPS)
    assert differences == [], differences


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
@pytest.mark.parametrize("name", STREAMED)
def test_recorded_streams_keep_their_framing(name):
    """What the raw captures showed, kept offline: numbered from zero without a gap, one ending, no [DONE].

    The capture kept only each event's JSON; that every label matched its type is held on the simulator's side.
    """
    events = LIVE[name]["events"]
    assert stream_problems(events) == []
    assert [event["sequence_number"] for event in events] == list(range(len(events)))
    assert sum(event["type"] in TERMINAL for event in events) == 1


def test_the_comparators_reject_the_planted_mismatches():
    """The two false passes the 12 December 2026 review planted (docs/performance/review-2026-12-12.md, check.py).

    An integer and a boolean in two array items once matched one item holding a null and a string; a stream
    with its last event repeated once matched the stream it came from.
    """
    planted = shape_differences({"output": [{"a": 1}, {"b": True}]}, {"output": [{"a": None, "b": "false"}]})
    assert ".output: 2 items live, 1 ours" in planted
    assert ".output[0].a: number live, null ours" in planted
    assert ".output[0].b: only ours" in planted
    with pytest.raises(AssertionError):
        same_shape({"output": [{"a": 1}, {"b": True}]}, {"output": [{"a": None, "b": "false"}]})
    for name in STREAMED:
        events = LIVE[name]["events"]
        assert stream_differences(events, events) == []
        repeated = json.loads(json.dumps(events))
        repeated.insert(-1, repeated[-1])
        assert stream_differences(events, repeated) != [], name
    # Pieces of different items or indexes are not one run, and an event out of place is caught.
    pieces = [{"type": "response.output_text.delta", "output_index": i, "content_index": 0} for i in (0, 0, 1)]
    assert [len(run) for run in stream_runs(pieces)] == [2, 1]
    swapped = json.loads(json.dumps(LIVE["stream"]["events"]))
    swapped[2], swapped[3] = swapped[3], swapped[2]
    assert stream_differences(LIVE["stream"]["events"], swapped) != []


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
@pytest.mark.parametrize("name", REFUSED)
def test_parameters_the_model_refuses_are_refused_as_live(client, name):
    live = {field: value for field, value in LIVE[name]["body"]["error"].items() if field != "request_id"}
    refused = ask(client, name)
    assert refused.json() == {"error": live}
    assert_same_header_names(LIVE[name]["headers"], refused.headers)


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
            ours |= fields(sse_data_events(answer))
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
    answered = ask(limited(make_client), name)
    assert answered.headers["x-ratelimit-remaining-tokens"] == live["x-ratelimit-remaining-tokens"]
    # The same headers, by name, as the live answer carried.
    assert_same_header_names(live, answered.headers)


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


# --- The project endpoint's own errors ------------------------------------
#
# The recordings came through a project endpoint, which answered three errors in
# its own shape. The simulator maps exactly those on a request sent under a
# project prefix (app/main.py:ProjectEndpointAlias marks it, app/errors.py builds
# the bodies) and keeps the account endpoint's shape everywhere else. Other
# project errors are unrecorded, so they keep the account shape; the effort-max
# exception stays (tests/test_live_v1_replies.py).
PROJECT_ERRORS = ["missing-input", "unknown-previous", "unknown-model"]


def body_of(response: Any) -> dict[str, Any]:
    """The JSON of a response a helper returned rather than sent."""
    assert isinstance(response, JSONResponse), response
    return json.loads(bytes(response.body))


def refuse(client, name: str, prefix: str):
    """Send a recorded request whose refusal does not depend on the deployment answering."""
    request = {**LIVE[name]["request"]}
    if name != "unknown-model":
        request["model"] = "gpt-demo"
    return client.post(f"{prefix}/openai/v1/responses", headers=API_HEADERS, json=request)


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
@pytest.mark.parametrize("name", PROJECT_ERRORS)
def test_a_project_answers_its_recorded_errors_as_recorded(client, name):
    refused = refuse(client, name, PROJECT)
    assert refused.status_code == LIVE[name]["status"]
    # Through the capture's own sanitiser, so the request id is the one thing that may differ.
    assert clean(refused.json()) == LIVE[name]["body"]
    assert refused.headers["content-type"] == LIVE[name]["headers"]["content-type"]
    assert_same_header_names(LIVE[name]["headers"], refused.headers)
    assert "x-ms-error-code" not in refused.headers
    error = refused.json()["error"]
    request_id = error.get("request_id") or error["additionalInfo"]["request_id"]
    assert uuid.UUID(hex=request_id)
    if "additionalInfo" in error:
        assert error["message"].endswith(f"[Request ID: {request_id}]")
    again = refuse(client, name, PROJECT).json()["error"]
    assert (again.get("request_id") or again["additionalInfo"]["request_id"]) != request_id


ACCOUNT_ERRORS = {
    # No account-endpoint capture of these two: the simulator's own wording, not a recorded one.
    "missing-input": {
        "message": "'input' is required (string or array).",
        "type": "invalid_request_error",
        "param": "input",
        "code": None,
    },
    "unknown-previous": {
        "message": "Previous response with id 'resp_absent' not found.",
        "type": "invalid_request_error",
        "param": "previous_response_id",
        "code": "previous_response_not_found",
    },
    # Recorded at the account endpoint (tests/fixtures/live_v1.json, responses-unknown-model).
    "unknown-model": body_of(errors.v1_deployment_not_found())["error"],
}


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
@pytest.mark.parametrize("name", PROJECT_ERRORS)
def test_the_account_endpoint_keeps_its_own_shape_for_the_same_errors(client, name):
    refused = refuse(client, name, "")
    assert refused.status_code == LIVE[name]["status"]
    assert refused.json() == {"error": ACCOUNT_ERRORS[name]}
    # The documented divergence from the project's recorded reply.
    assert clean(refused.json()) != LIVE[name]["body"]


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
def test_only_the_recorded_project_errors_are_mapped(client):
    # A chat call under a project prefix has no project recording: it keeps the account shape.
    chat = {"model": "no-such-deployment", "messages": [{"role": "user", "content": "Return pong."}]}
    for prefix in ("", PROJECT):
        refused = client.post(f"{prefix}/openai/v1/chat/completions", headers=API_HEADERS, json=chat)
        assert refused.json() == body_of(errors.v1_deployment_not_found()), prefix
    # An empty input is refused, but the project's answer to it was not recorded.
    empty = client.post(f"{PROJECT}/openai/v1/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": []})
    assert empty.json()["error"]["code"] is None
    # A refused parameter is still named first, before a missing input.
    first = client.post(
        f"{PROJECT}/openai/v1/responses", headers=API_HEADERS, json={"model": "gpt-demo", "background": True}
    )
    assert first.json()["error"]["param"] == "background"
    # A stored response chains under any project name: no project isolation is modelled.
    created = client.post(
        f"{PROJECT}/openai/v1/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": "hi"}
    )
    chained = {"model": "gpt-demo", "input": "And?", "previous_response_id": created.json()["id"]}
    assert client.post("/api/projects/other/openai/v1/responses", headers=API_HEADERS, json=chained).status_code == 200


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
def test_the_alias_marks_project_requests_before_dropping_the_prefix():
    async def echo(request: Request) -> Response:
        return JSONResponse({"path": request.url.path, "project": errors.from_project(request)})

    app = Starlette(routes=[Route("/{path:path}", echo)])
    app.add_middleware(ProjectEndpointAlias)

    client = TestClient(app)
    assert client.get("/api/projects/p/openai/v1/responses").json() == {"path": "/openai/v1/responses", "project": True}
    assert client.get("/openai/v1/responses").json() == {"path": "/openai/v1/responses", "project": False}
    # Only the v1 API is aliased.
    assert client.get("/api/projects/p/agents").json() == {"path": "/api/projects/p/agents", "project": False}


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
def test_input_checks_differ_only_for_a_missing_input_on_a_project():
    for project in (False, True):
        absent = _validate_responses_body({"model": "gpt-demo"}, project=project)
        assert body_of(absent)["error"]["code"] == ("missing_required_parameter" if project else None)
        for value in ([], 3):
            refused = _validate_responses_body({"model": "gpt-demo", "input": value}, project=project)
            assert body_of(refused)["error"] == {
                "message": "'input' is required (string or array).",
                "type": "invalid_request_error",
                "param": "input",
                "code": None,
            }
    # The input reader is shared with the conversation routes, which name their own field: never mapped.
    assert body_of(response_input_entries(None, "items"))["error"]["param"] == "items"


# --- Every capture is compared or excluded --------------------------------
#
# Each recorded case names the test that holds the simulator to it, or why none can.
CAPTURES = {
    **dict.fromkeys(COMPARED[:-1], "test_answers_have_the_live_shape"),
    "jailbreak": "test_a_blocked_prompt_is_an_error_but_streams_a_refusal",
    **dict.fromkeys(STREAMED, "test_streams_have_the_live_events"),
    **dict.fromkeys(REFUSED, "test_parameters_the_model_refuses_are_refused_as_live"),
    "bad-effort": "test_an_effort_nobody_knows_is_refused_for_the_same_field",
    **dict.fromkeys(["burst", "tokens"], "test_a_spent_limit_is_refused_in_the_live_shape"),
    **dict.fromkeys(PROJECT_ERRORS, "test_a_project_answers_its_recorded_errors_as_recorded"),
}
EXCLUDED = {
    # The simulator serves effort max on both endpoints with the account endpoint's rules on purpose;
    # tests/test_live_v1_replies.py::test_effort_max_is_taken_on_responses_as_the_account_endpoint_takes_it
    # holds that exception against this recording.
    "effort-max": "deliberately answered as the account endpoint answered it",
}


def test_every_capture_is_compared_or_excluded_with_a_reason():
    assert CAPTURES.keys() | EXCLUDED.keys() == LIVE.keys()
    assert not CAPTURES.keys() & EXCLUDED.keys()
    assert all(callable(globals().get(test)) for test in CAPTURES.values())
    assert all(reason for reason in EXCLUDED.values())


def test_the_capture_parser_can_keep_ids_apart_and_the_framing(tmp_path):
    """scripts/live_fixture.py: the default still folds every id of a kind into one, as the committed fixtures were
    made; the opt-in flags give each id its own pseudonym and keep each stream's labels and [DONE] count."""
    first, second = "resp_" + "a" * 20, "resp_" + "b" * 20
    stream = "".join(
        f"event: {kind}\ndata: {json.dumps({'type': kind, 'response': {'id': rid}})}\n\n"
        for kind, rid in (("response.created", first), ("response.completed", first))
    )
    (tmp_path / "s.request.json").write_text("{}")
    (tmp_path / "s.headers").write_text("HTTP/1.1 200 OK\ncontent-type: text/event-stream\nx-tenant: secret\n")
    (tmp_path / "s.body").write_text(stream + "data: [DONE]\n\n")
    (tmp_path / "j.request.json").write_text(json.dumps({"previous_response_id": second}))
    (tmp_path / "j.headers").write_text("HTTP/1.1 200 OK\ncontent-type: application/json\n")
    (tmp_path / "j.body").write_text(json.dumps({"id": second, "previous": first}))

    default = live_fixture.capture(tmp_path, "s")
    assert [event["response"]["id"] for event in default["events"]] == ["resp_id", "resp_id"]
    assert "framing" not in default and default["headers"] == {"content-type": "text/event-stream"}

    ids = live_fixture.Pseudonyms()
    stable = live_fixture.capture(tmp_path, "s", ids, keep_framing=True)
    assert [event["response"]["id"] for event in stable["events"]] == ["resp_1", "resp_1"]
    assert stable["framing"] == {"labels": ["response.created", "response.completed"], "done": 1}
    # The same id is the same pseudonym across captures; another id gets the next one.
    assert live_fixture.capture(tmp_path, "j", ids)["body"] == {"id": "resp_2", "previous": "resp_1"}
