"""Chat completions, embeddings and v1 errors, held to replies recorded from a live resource.

tests/fixtures/live_v1.json holds gpt-6.1-terra's and text-embedding-3-small's
replies of 11 December 2026, recorded through a temporary gateway API that sent
them to the resource's /openai/v1 routes (docs/LIVE-CAPTURE.md, Part B). Each
request is sent to the simulator and the answers must have the same status and
fields, with the same JSON kinds at the same array positions, apart from the
gaps listed here. Chat streams are compared chunk for chunk, with only
consecutive pieces of one choice's text or one tool call collapsed. The simulator's deployment serves the
recorded model, so the model's own parameter rules apply (app/model_rules.py).
"""

from __future__ import annotations

import base64
import json
import struct
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.conftest import API_HEADERS, base_config, reasoning_config
from tests.test_entra_auth import JwksServer, Keypair, bearer, entra_config
from tests.test_live_replies import LIVE as PROJECT_LIVE
from tests.test_live_replies import (
    NOT_COMPARED,
    PROJECT,
    REQUEST_HEADERS,
    assert_responses_framing,
    assert_same_header_names,
    fields,
    limited,
    shape_differences,
    stream_differences,
    stream_problems,
    without,
)

LIVE: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "live_v1.json").read_text())
MODELS = {"gpt-6.1-terra": "gpt-demo", "text-embedding-3-small": "text-embedding-demo"}

NOT_SIMULATED = {
    # Azure's own serving details.
    ".routing",
    ".usage.latency_checkpoint",
    ".latency_checkpoint",
    ".obfuscation",
    ".usage.prompt_tokens_details.cache_write_tokens",
    # Sent back only when the request names it here.
    ".service_tier",
    # The simulator does not detect protected material.
    ".choices.content_filter_results.protected_material_text",
    ".choices.content_filter_results.protected_material_code",
}
SIMULATOR_ONLY = {
    # The simulator's prompt shields check for indirect attacks, which this deployment's guardrail did not run.
    ".prompt_filter_results.content_filter_results.indirect_attack",
}
# Where a recorded value and the simulator's are of different JSON kinds: a known divergence, held by its own
# strict xfail below rather than hidden.
KIND_GAPS = {".system_fingerprint": "live sent null; the simulator sends a fingerprint string (app/engine.py)"}
CHATS = ["chat", "chat-low", "chat-cut", "chat-json", "chat-tool"]
CHAT_STREAMS = ["chat-stream", "chat-cut-stream", "chat-tool-stream"]
EMBEDDINGS = ["embeddings", "embeddings-again", "embeddings-later"]
NOT_FOUND = ["chat-unknown-model", "responses-unknown-model", "embeddings-unknown"]
# Parameters the model refuses on chat, matched field for field.
REFUSED = ["chat-max-tokens", "chat-temperature", "chat-minimal"]


@pytest.fixture
def client(make_client):
    """A deployment of the model the replies were recorded from."""
    return make_client(reasoning_config())


def chat_shape_differences(live: Any, ours: Any) -> list[str]:
    return shape_differences(
        live, ours, live_only=NOT_SIMULATED, ours_only=SIMULATOR_ONLY, skipped=frozenset(), kind_gaps=KIND_GAPS
    )


def same_shape(live: Any, ours: Any) -> None:
    differences = chat_shape_differences(live, ours)
    assert differences == [], differences


def ask(client, name: str):
    """Send a recorded request to the simulator as it was sent, but for the deployment's name."""
    recorded = LIVE[name]
    request = {**recorded["request"], "model": MODELS.get(recorded["request"]["model"], "no-such-deployment")}
    response = client.post(f"/openai/v1{recorded['path']}", headers=API_HEADERS, json=request)
    assert response.status_code == recorded["status"], response.text
    return response


def chunks(response) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]


def kind(chunk: dict[str, Any]) -> str:
    """What a chat chunk carries: the prompt's verdict, the opening, a piece, the finish or the usage."""
    if "prompt_filter_results" in chunk:
        return "verdict"
    if not chunk["choices"]:
        return "usage"
    choice = chunk["choices"][0]
    if choice["finish_reason"]:
        return "finish"
    return "opening" if "role" in choice["delta"] else "piece"


def piece_of(chunk: dict[str, Any]) -> tuple[Any, ...] | None:
    """Which run a piece belongs to: its choice, and its text or the tool call it extends. Others are no run."""
    if kind(chunk) != "piece":
        return None
    choice = chunk["choices"][0]
    calls = choice["delta"].get("tool_calls")
    return (choice["index"], "tool", calls[0]["index"]) if calls else (choice["index"], *sorted(choice["delta"]))


def chunk_runs(events: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Chunks in order, with consecutive pieces of the same choice's text or tool call together."""
    runs: list[list[dict[str, Any]]] = []
    for chunk in events:
        key = piece_of(chunk)
        if key is not None and runs and piece_of(runs[-1][-1]) == key:
            runs[-1].append(chunk)
        else:
            runs.append([chunk])
    return runs


def chat_stream_problems(events: list[dict[str, Any]]) -> list[str]:
    """What is wrong with one chat stream on its own: order, identity and the arguments it rebuilds."""
    kinds = [kind(chunk) for chunk in events]
    found = []
    if kinds.count("finish") != 1 or kinds.count("opening") != 1:
        found.append(f"chunks {kinds}")
    expected = sorted(kinds, key=["verdict", "opening", "piece", "finish", "usage"].index)
    if kinds != expected or kinds.count("usage") > 1 or kinds.count("verdict") > 1:
        found.append(f"chunks out of order: {kinds}")
    answered = [chunk for chunk in events if kind(chunk) != "verdict"]
    for field in ("id", "model", "created", "object"):
        if len({chunk[field] for chunk in answered}) > 1:
            found.append(f"more than one {field}")
    arguments: dict[int, str] = {}
    for chunk in answered:
        for call in (chunk["choices"] or [{"delta": {}}])[0]["delta"].get("tool_calls") or []:
            arguments[call["index"]] = arguments.get(call["index"], "") + call["function"]["arguments"]
    finish = [chunk["choices"][0]["finish_reason"] for chunk in events if kind(chunk) == "finish"]
    if finish == ["tool_calls"]:
        for index, joined in arguments.items():
            try:
                json.loads(joined)
            except json.JSONDecodeError:
                found.append(f"tool call {index} arguments do not rebuild: {joined!r}")
    return found


def streamed_text(events: list[dict[str, Any]]) -> str:
    return "".join(
        chunk["choices"][0]["delta"].get("content") or "" for chunk in events if kind(chunk) in ("opening", "piece")
    )


def chat_stream_differences(live: list[dict[str, Any]], ours: list[dict[str, Any]]) -> list[str]:
    """How two chat streams differ, allowing only the number of pieces in a run and the text they carry."""
    found = [f"live {problem}" for problem in chat_stream_problems(live)]
    found += [f"ours {problem}" for problem in chat_stream_problems(ours)]
    live_runs, our_runs = chunk_runs(live), chunk_runs(ours)
    if [piece_of(r[0]) or kind(r[0]) for r in live_runs] != [piece_of(r[0]) or kind(r[0]) for r in our_runs]:
        return [*found, f"chunks {[kind(r[0]) for r in live_runs]} live, {[kind(r[0]) for r in our_runs]} ours"]
    for theirs, mine in zip(live_runs, our_runs, strict=True):
        for chunk in mine:
            found += chat_shape_differences(theirs[0], chunk)
        for chunk in theirs[1:]:
            found += chat_shape_differences(chunk, mine[0])
        if (
            kind(mine[0]) == "opening"
            and mine[0]["choices"][0]["delta"].keys() != theirs[0]["choices"][0]["delta"].keys()
        ):
            found.append("the opening deltas differ")
        if (
            kind(mine[0]) == "finish"
            and mine[0]["choices"][0]["finish_reason"] != theirs[0]["choices"][0]["finish_reason"]
        ):
            found.append("the finish reasons differ")
    if bool(streamed_text(live)) != bool(streamed_text(ours)):
        found.append("one stream sends text and the other none")
    return found


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", CHATS)
def test_chat_answers_have_the_live_shape(client, name):
    live, ours = LIVE[name]["body"], ask(client, name).json()
    assert ours["choices"][0]["finish_reason"] == live["choices"][0]["finish_reason"]
    assert ours["choices"][0]["message"].keys() == live["choices"][0]["message"].keys()
    # With no effort named, the model's default is spent on the prompts the live model spent it on.
    spent = [reply["usage"]["completion_tokens_details"]["reasoning_tokens"] for reply in (ours, live)]
    assert bool(spent[0]) == bool(spent[1])
    if live["choices"][0]["content_filter_results"] == {}:
        assert ours["choices"][0]["content_filter_results"] == {}
    same_shape(live, ours)


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", CHAT_STREAMS)
def test_chat_streams_have_the_live_chunks(client, name):
    answered = ask(client, name)
    # Live ended every chat stream with one [DONE], after the last JSON chunk.
    data = [line[6:] for line in answered.text.splitlines() if line.startswith("data: ")]
    assert data.count("[DONE]") == 1 and data[-1] == "[DONE]"
    differences = chat_stream_differences(LIVE[name]["events"], chunks(answered))
    assert differences == [], differences


def chunks_of(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each run's first chunk: only consecutive pieces of one choice's text or one tool call are one run."""
    return [run[0] for run in chunk_runs(events)]


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", CHAT_STREAMS)
def test_recorded_chat_streams_keep_their_framing(name):
    """What the raw captures showed, kept offline: the verdict first, one opening, one finish, the usage last.

    The capture dropped the one [DONE] each stream ended with; the simulator's is held above.
    """
    events = LIVE[name]["events"]
    assert chat_stream_problems(events) == []
    assert kind(events[0]) == "verdict" and kind(events[-1]) == "usage"


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
def test_the_account_responses_stream_has_the_live_events(client):
    events = LIVE["responses-stream"]["events"]
    assert stream_problems(events) == []
    ours = assert_responses_framing(ask(client, "responses-stream").text)
    # Unlike the project's streams, the account's sent tool_choice "auto" with no tools, as the simulator does.
    differences = stream_differences(events, ours)
    assert differences == [], differences


def test_the_chat_comparators_reject_the_planted_mismatch():
    """The review's planted false pass (docs/performance/review-2026-12-12.md, check.py).

    Fifteen recorded frames once reduced to five groups, so a repeated final frame went unnoticed.
    """
    for name in CHAT_STREAMS:
        events = LIVE[name]["events"]
        repeated = json.loads(json.dumps(events))
        repeated.insert(-1, repeated[-1])
        assert chunks_of(repeated) != chunks_of(events)
        differences = chat_stream_differences(events, repeated)
        assert any(problem.startswith("ours chunks out of order") for problem in differences), name
    # A finish reason or a tool call's index that differs is caught too.
    cut = json.loads(json.dumps(LIVE["chat-stream"]["events"]))
    next(chunk for chunk in cut if kind(chunk) == "finish")["choices"][0]["finish_reason"] = "length"
    assert "the finish reasons differ" in chat_stream_differences(LIVE["chat-stream"]["events"], cut)
    moved = json.loads(json.dumps(LIVE["chat-tool-stream"]["events"]))
    moved[3]["choices"][0]["delta"]["tool_calls"][0]["index"] = 1
    assert chat_stream_differences(LIVE["chat-tool-stream"]["events"], moved) != []


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.xfail(strict=True, reason="live chat sent system_fingerprint null; the simulator sends a string")
@pytest.mark.parametrize("name", ["chat", "chat-stream"])
def test_the_system_fingerprint_is_null_as_live(client, name):
    recorded = LIVE[name].get("body") or LIVE[name]["events"][-1]
    answered = ask(client, name)
    ours = answered.json() if "body" in LIVE[name] else chunks(answered)[-1]
    assert recorded["system_fingerprint"] is None
    assert ours["system_fingerprint"] is None


@pytest.fixture
def live_embeddings_client(make_client):
    """The recorded embeddings model at the 1,536 dimensions it was recorded at, apart from the 256-wide demo."""
    config = reasoning_config()
    config["deployments"][2]["dimensions"] = 1536
    return make_client(config)


def test_the_demo_embeddings_deployment_stays_256_wide(client):
    """The APIM demo's width is not the recorded model's; the replay below configures its own."""
    answered = client.post(
        "/openai/v1/embeddings", headers=API_HEADERS, json={"model": "text-embedding-demo", "input": "pong"}
    )
    assert len(answered.json()["data"][0]["embedding"]) == 256


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", EMBEDDINGS)
def test_embeddings_have_the_live_shape(live_embeddings_client, name):
    live, ours = LIVE[name]["body"], ask(live_embeddings_client, name).json()
    assert fields(ours) == fields(live)
    assert len(ours["data"]) == len(live["data"])
    assert [item["index"] for item in ours["data"]] == [item["index"] for item in live["data"]]
    for mine, theirs in zip(ours["data"], live["data"], strict=True):
        if isinstance(theirs["embedding"], str):
            assert isinstance(mine["embedding"], str)
            mine_bytes, theirs_bytes = base64.b64decode(mine["embedding"]), base64.b64decode(theirs["embedding"])
            assert len(mine_bytes) == len(theirs_bytes)
            floats = struct.unpack(f"<{len(theirs_bytes) // 4}f", mine_bytes)
            assert len(floats) == len(theirs_bytes) // 4 == LIVE[name]["request"]["dimensions"]
        else:
            assert len(mine["embedding"]) == len(theirs["embedding"])


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", NOT_FOUND)
def test_an_unknown_deployment_is_refused_as_live(client, name):
    refused = ask(client, name)
    assert refused.json() == LIVE[name]["body"]
    assert "x-ms-error-code" not in refused.headers


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", REFUSED)
def test_chat_parameters_the_model_refuses_are_refused_as_live(client, name):
    assert ask(client, name).json() == LIVE[name]["body"]


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
def test_function_tools_with_an_effort_are_refused_as_live(client):
    # The recorded request names no effort: the model's default is what refuses it.
    assert "reasoning_effort" not in LIVE["chat-tool-reasoning"]["request"]
    assert ask(client, "chat-tool-reasoning").json() == LIVE["chat-tool-reasoning"]["body"]
    # With effort none the same tools are called, as recorded.
    assert LIVE["chat-tool"]["request"]["reasoning_effort"] == "none"
    assert ask(client, "chat-tool").json()["choices"][0]["finish_reason"] == "tool_calls"


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
def test_effort_max_is_taken_on_responses_as_the_account_endpoint_takes_it(client):
    # The same request was refused through the project endpoint (invalid_payload). The simulator
    # serves both paths with the account endpoint's code, so it answers on both.
    assert PROJECT_LIVE["effort-max"]["request"] == LIVE["responses-max"]["request"]
    assert (PROJECT_LIVE["effort-max"]["status"], LIVE["responses-max"]["status"]) == (400, 200)
    for prefix in ("", "/api/projects/demo"):
        request = {**LIVE["responses-max"]["request"], "model": "gpt-demo"}
        answer = client.post(f"{prefix}/openai/v1/responses", headers=API_HEADERS, json=request)
        assert answer.status_code == 200, prefix
        assert answer.json()["reasoning"]["effort"] == LIVE["responses-max"]["body"]["reasoning"]["effort"] == "max"


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", ["chat-jailbreak", "chat-jailbreak-stream"])
def test_a_blocked_chat_prompt_is_refused_as_live(client, name):
    live, ours = LIVE[name]["body"]["error"], ask(client, name).json()["error"]
    # Chat refuses a blocked prompt with a 400 even when streaming, unlike Responses.
    for field in ("message", "type", "param", "code", "status"):
        assert ours[field] == live[field], field
    assert ours["innererror"]["code"] == live["innererror"]["code"]
    verdict = ours["innererror"]["content_filter_result"]
    assert verdict.keys() - {"indirect_attack"} == live["innererror"]["content_filter_result"].keys()
    assert verdict["jailbreak"] == {"detected": True, "filtered": True}


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
def test_a_request_with_no_credential_is_refused_as_live(client):
    refused = client.post("/openai/v1/chat/completions", json=LIVE["no-credential"]["request"])
    assert (refused.status_code, refused.json()) == (401, LIVE["no-credential"]["body"])


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
def test_a_spent_chat_limit_is_refused_as_live(make_client):
    config = base_config()
    config["deployments"][0]["requests_per_minute"] = 1
    client = make_client(config)
    body = {"model": "gpt-demo", "messages": [{"role": "user", "content": "Return pong."}]}
    assert client.post("/openai/v1/chat/completions", headers=API_HEADERS, json=body).status_code == 200
    refused = client.post("/openai/v1/chat/completions", headers=API_HEADERS, json=body)
    live = LIVE["chat-burst"]
    assert refused.status_code == live["status"] == 429
    assert refused.json()["error"].keys() == live["body"]["error"].keys()
    for field in ("type", "param", "code"):
        assert refused.json()["error"][field] == live["body"]["error"][field]
    assert "have exceeded request rate limit." in refused.json()["error"]["message"]
    assert "x-ms-error-code" not in refused.headers
    assert int(refused.headers["retry-after"]) >= 1 and int(live["headers"]["retry-after"]) >= 1


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
def test_the_chat_request_limit_headers_are_the_live_ones(make_client):
    client = limited(make_client)
    answered = ask(client, "chat-low")
    for header in REQUEST_HEADERS:
        assert answered.headers[header] == LIVE["chat-low"]["headers"][header], header
    for _ in range(9):
        assert ask(client, "chat-low").status_code == 200
    refused, live = ask(client, "chat-burst"), LIVE["chat-burst"]["headers"]
    for header in ("retry-after", *REQUEST_HEADERS):
        if header != "x-ratelimit-reset-requests":
            assert refused.headers[header] == live[header], header
    assert (refused.headers["x-ratelimit-reset-requests"], live["x-ratelimit-reset-requests"]) == ("66", "65")


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
def test_a_responses_answer_reports_what_the_account_endpoint_reports(client):
    """The fields a request did not set: the same names and the same values as the account endpoint's reply."""
    live, ours = LIVE["responses"]["body"], ask(client, "responses").json()
    live_only = {"access_programs", "prompt_cache_retention", "tool_usage"}
    assert live.keys() - ours.keys() == live_only
    assert ours.keys() - live.keys() == {"output_text", "conversation"}
    varying = {"id", "created_at", "completed_at", "output", "usage", "content_filters", "model"}
    for field in live.keys() - live_only - varying:
        assert ours[field] == live[field], field
    # A stream opens with tier "auto" live; the simulator reports the served tier throughout.
    opened = LIVE["responses-stream"]["events"][0]["response"]
    assert (opened["service_tier"], live["service_tier"]) == ("auto", "default")


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", ["chat", "chat-stream", "embeddings", "responses", "responses-stream"])
def test_every_answer_names_the_model_it_served(make_client, name):
    config = reasoning_config()
    config["deployments"][2]["model_version"] = "1"  # the embeddings model is not a listed one, so it names its version
    answered = ask(make_client(config), name)
    assert answered.headers["x-ms-served-model"] == LIVE[name]["headers"]["x-ms-served-model"]


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", ["chat-jailbreak", "chat-minimal", "chat-unknown-model", "responses-jailbreak"])
def test_no_refusal_names_a_served_model(client, name):
    assert "x-ms-served-model" not in ask(client, name).headers
    assert "x-ms-served-model" not in LIVE[name]["headers"]


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
def test_embeddings_answers_carry_only_the_live_rate_headers_with_the_live_charge(make_client):
    client = limited(make_client)
    client.app.state.foundry.rate_limits.clock = lambda: 1000.0 + 10 * requests_sent[0]
    requests_sent = [0]
    # Three requests in one minute, ten seconds apart: one token, then two and two.
    for name in EMBEDDINGS:
        answered, live = ask(client, name), LIVE[name]["headers"]
        requests_sent[0] += 1
        ours = {header: value for header, value in answered.headers.items() if header.startswith("x-ratelimit")}
        assert ours == {header: value for header, value in live.items() if header.startswith("x-ratelimit")}, name


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", [*CHATS[:-1], *CHAT_STREAMS[:-1]])
def test_a_chat_request_is_charged_what_live_charged_it(make_client, name):
    """Each was the first of its minute: a quarter of the prompt's characters and 8 more, whatever the answer was."""
    live = LIVE[name]["headers"]
    assert live["x-ratelimit-remaining-requests"] == "9"
    answered = ask(limited(make_client), name)
    assert answered.headers["x-ratelimit-remaining-tokens"] == live["x-ratelimit-remaining-tokens"]
    assert_same_header_names(live, answered.headers)


def test_the_listed_gaps_are_real(client):
    """Every listed path is in a recorded reply and not in the simulator's, or the other way round."""
    recorded = set().union(*(fields(LIVE[n].get("body", LIVE[n].get("events"))) for n in CHATS + CHAT_STREAMS))
    ours = set().union(
        *(fields(chunks(ask(client, n)) if n in CHAT_STREAMS else ask(client, n).json()) for n in CHATS + CHAT_STREAMS)
    )
    assert {gap for gap in NOT_SIMULATED if not without(recorded, {gap}) < recorded} == set(), "never recorded"
    assert {gap for gap in NOT_SIMULATED if not without(ours, {gap}) == ours} == set(), "now simulated"
    assert {extra for extra in SIMULATOR_ONLY if not without(ours, {extra}) < ours} == set(), "never sent"
    assert {extra for extra in SIMULATOR_ONLY if not without(recorded, {extra}) == recorded} == set(), "recorded"


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
def test_a_project_responses_answer_has_the_live_shape(make_client):
    """Recorded through the same gateway, but sent on to a project endpoint: replayed under a project prefix."""
    recorded = LIVE["project-responses"]
    request = {**recorded["request"], "model": "gpt-demo"}
    answered = limited(make_client).post(f"{PROJECT}/openai/v1/responses", headers=API_HEADERS, json=request)
    assert answered.status_code == recorded["status"]
    live, ours = recorded["body"], answered.json()
    for field in ("status", "incomplete_details", "reasoning", "tool_choice", "service_tier", "truncation"):
        assert ours[field] == live[field], field
    assert [item["type"] for item in ours["output"]] == [item["type"] for item in live["output"]]
    differences = shape_differences(live, ours, skipped=NOT_COMPARED)
    assert differences == [], differences
    assert answered.headers["x-ratelimit-remaining-tokens"] == recorded["headers"]["x-ratelimit-remaining-tokens"]
    assert_same_header_names(recorded["headers"], answered.headers)


@pytest.mark.contract("V1-RESPONSES-LIVE-SHAPE")
def test_a_blocked_responses_prompt_is_refused_as_the_account_endpoint_refused_it(client):
    live, ours = LIVE["responses-jailbreak"]["body"]["error"], ask(client, "responses-jailbreak").json()["error"]
    for field in ("message", "type", "param", "code", "innererror"):
        assert ours[field] == live[field], field
    differences = shape_differences(live, ours)
    assert differences == [], differences


def no_role_client(make_client, keys: Keypair):
    """Keyless auth with one synthetic principal that holds no role, named as the capture names every principal."""
    client = make_client(entra_config(roles={"someone-else": ["Cognitive Services OpenAI User"]}))
    client.app.state.foundry.jwks.transport = httpx.MockTransport(JwksServer(keys))
    return client


@pytest.mark.contract("AOAI-ENTRA-AUTH")
@pytest.mark.parametrize("name", ["no-role", "no-role-embeddings"])
def test_a_principal_without_a_role_is_refused_as_live(make_client, name):
    keys = Keypair("kid-live")
    recorded = LIVE[name]
    request = {**recorded["request"], "model": MODELS[recorded["request"]["model"]]}
    refused = no_role_client(make_client, keys).post(
        f"/openai/v1{recorded['path']}", headers=bearer(keys.token(oid="principal-id")), json=request
    )
    assert refused.status_code == recorded["status"] == 401
    assert refused.json() == recorded["body"]


@pytest.mark.contract("AOAI-ENTRA-AUTH")
@pytest.mark.parametrize("name", ["no-role", "no-role-embeddings"])
def test_a_role_refusal_carries_only_the_live_headers(make_client, name):
    keys = Keypair("kid-live")
    recorded = LIVE[name]
    request = {**recorded["request"], "model": MODELS[recorded["request"]["model"]]}
    refused = no_role_client(make_client, keys).post(
        f"/openai/v1{recorded['path']}", headers=bearer(keys.token(oid="principal-id")), json=request
    )
    assert "x-ms-error-code" not in recorded["headers"]
    assert_same_header_names(recorded["headers"], refused.headers)


# --- Every capture is compared or excluded --------------------------------
CAPTURES = {
    **dict.fromkeys(CHATS, "test_chat_answers_have_the_live_shape"),
    **dict.fromkeys(CHAT_STREAMS, "test_chat_streams_have_the_live_chunks"),
    **dict.fromkeys(EMBEDDINGS, "test_embeddings_have_the_live_shape"),
    **dict.fromkeys(NOT_FOUND, "test_an_unknown_deployment_is_refused_as_live"),
    **dict.fromkeys(REFUSED, "test_chat_parameters_the_model_refuses_are_refused_as_live"),
    "chat-tool-reasoning": "test_function_tools_with_an_effort_are_refused_as_live",
    "responses-max": "test_effort_max_is_taken_on_responses_as_the_account_endpoint_takes_it",
    **dict.fromkeys(["chat-jailbreak", "chat-jailbreak-stream"], "test_a_blocked_chat_prompt_is_refused_as_live"),
    "no-credential": "test_a_request_with_no_credential_is_refused_as_live",
    "chat-burst": "test_a_spent_chat_limit_is_refused_as_live",
    "responses": "test_a_responses_answer_reports_what_the_account_endpoint_reports",
    "responses-stream": "test_the_account_responses_stream_has_the_live_events",
    "responses-jailbreak": "test_a_blocked_responses_prompt_is_refused_as_the_account_endpoint_refused_it",
    "project-responses": "test_a_project_responses_answer_has_the_live_shape",
    **dict.fromkeys(["no-role", "no-role-embeddings"], "test_a_principal_without_a_role_is_refused_as_live"),
}
# Recorded cases held only in part, and why the rest of each is not compared.
PARTLY_COMPARED = {
    # At effort max the recorded answer was a completed message; the simulator spends the whole 64-token budget on
    # reasoning and is incomplete. Only the accepted effort is compared.
    "responses-max": "the simulator's estimated reasoning spend at effort max differs from the generated answer's",
}


def test_every_capture_is_compared_or_excluded_with_a_reason():
    assert CAPTURES.keys() == LIVE.keys()
    assert all(callable(globals().get(test)) for test in CAPTURES.values())
    assert PARTLY_COMPARED.keys() <= CAPTURES.keys() and all(PARTLY_COMPARED.values())
