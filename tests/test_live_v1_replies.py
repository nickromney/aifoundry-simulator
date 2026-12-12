"""Chat completions, embeddings and v1 errors, held to replies recorded from a live resource.

tests/fixtures/live_v1.json holds gpt-6.1-terra's and text-embedding-3-small's
replies of 11 December 2026, recorded through a temporary gateway API that sent
them to the resource's /openai/v1 routes (docs/LIVE-CAPTURE.md, Part B). Each
request is sent to the simulator and the answers must have the same status and
fields, apart from the gaps listed here. The simulator's deployment serves the
recorded model, so the model's own parameter rules apply (app/model_rules.py).
"""

from __future__ import annotations

import base64
import json
from itertools import groupby
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import API_HEADERS, base_config, reasoning_config
from tests.test_live_replies import LIVE as PROJECT_LIVE
from tests.test_live_replies import REQUEST_HEADERS, fields, limited, without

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


def same_shape(live: Any, ours: Any) -> None:
    assert without(fields(live), NOT_SIMULATED) - fields(ours) == set(), "live fields the simulator lacks"
    assert without(fields(ours), SIMULATOR_ONLY) - fields(live) == set(), "simulator fields the live reply lacks"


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
    """What a chat chunk carries, so runs of text or argument pieces compare as one."""
    if "prompt_filter_results" in chunk:
        return "verdict"
    if not chunk["choices"]:
        return "usage"
    choice = chunk["choices"][0]
    if choice["finish_reason"]:
        return "finish"
    return "opening" if "role" in choice["delta"] else "piece"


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
    live, ours = chunks_of(LIVE[name]["events"]), chunks_of(chunks(ask(client, name)))
    assert [kind(chunk) for chunk in ours] == [kind(chunk) for chunk in live]
    for mine, theirs in zip(ours, live, strict=True):
        same_shape(theirs, mine)
        if kind(mine) == "opening":
            assert mine["choices"][0]["delta"].keys() == theirs["choices"][0]["delta"].keys()


def chunks_of(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [next(same) for _, same in groupby(events, key=kind)]


@pytest.mark.contract("V1-CHAT-LIVE-SHAPE")
@pytest.mark.parametrize("name", EMBEDDINGS)
def test_embeddings_have_the_live_shape(client, name):
    live, ours = LIVE[name]["body"], ask(client, name).json()
    assert fields(ours) == fields(live)
    assert len(ours["data"]) == len(live["data"])
    for mine, theirs in zip(ours["data"], live["data"], strict=True):
        if isinstance(theirs["embedding"], str):
            assert len(base64.b64decode(mine["embedding"])) == len(base64.b64decode(theirs["embedding"]))
        elif "dimensions" in LIVE[name]["request"]:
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
    assert (
        ask(limited(make_client), name).headers["x-ratelimit-remaining-tokens"] == live["x-ratelimit-remaining-tokens"]
    )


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
