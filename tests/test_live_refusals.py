"""The refusals recorded on 17 December 2026 that need a state of their own, and those the simulator still differs on.

tests/test_live_surface_replies.py sends the rest of tests/fixtures/live_refusals.json.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from starlette.testclient import TestClient

from app.main import create_app
from scripts import live_replay
from scripts.live_replay import REFUSALS, STILL_DIFFERENT
from tests.conftest import API_HEADERS, CHAT_PATH, EMBEDDINGS_PATH, base_config
from tests.test_live_replies import assert_same_header_names

# Recorded on 18 December 2026. The code and headers are live's; its message names the operation another way.
NOT_YET = {"l-tokens-deployment": "live says 'Embeddings_Create under Azure OpenAI API version 2024-10-21'"}
SPENT = [
    pytest.param(name, marks=pytest.mark.xfail(reason=NOT_YET[name], strict=True)) if name in NOT_YET else name
    for name in sorted(name for name, seen in REFUSALS.items() if seen["status"] == 429)
]
V1 = "/openai/v1"
PROJECT_V1 = "/api/projects/demo/openai/v1"


def replay_client(tmp_path, **limits):
    document = live_replay.config()
    for deployment in document["deployments"]:
        deployment.update({k: v for k, v in limits.items() if k in deployment})
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(document))
    return TestClient(create_app(path))


def without_place(message: str) -> str:
    """Live's message without the region and pricing tier, which the simulator does not have."""
    message = message.replace(" in region", "").replace(" of your current AIServices S0 pricing tier", "")
    return message.partition(" Please contact Azure support")[0]


@pytest.mark.contract("RATE-LIMIT-REQUESTS", "RATE-LIMIT-TOKENS")
@pytest.mark.parametrize("name", SPENT)
def test_a_spent_limit_is_refused_as_live_on_every_endpoint(tmp_path, name):
    seen: dict[str, Any] = REFUSALS[name]
    if name in ("t3-tokens-models", "l-tokens-deployment"):
        client = replay_client(tmp_path, tokens_per_minute=1000)
        seen = {**seen, "request": {**seen["request"], "input": ["word " * 4] * 2049}}
    else:
        client = replay_client(tmp_path, requests_per_minute=1)
        client.app.state.foundry.rate_limits.clock = lambda: 1000.0
        while live_replay.send(client, name, seen).status_code == 200:
            pass
    refused, live = live_replay.send(client, name, seen), seen["body"]["error"]
    assert refused.status_code == seen["status"]
    ours = refused.json()["error"]
    assert {**ours, "message": ""} == {**live, "message": ""}
    assert ours["message"] == without_place(live["message"])
    assert_same_header_names(seen["headers"], refused.headers)


@pytest.mark.parametrize("name", sorted(STILL_DIFFERENT))
def test_what_the_replay_leaves_out_still_differs(tmp_path, name):
    """So that one put right is taken off the list, and replayed from then on."""
    problem = live_replay.difference(replay_client(tmp_path), name, REFUSALS[name], {})
    assert problem is not None and problem.startswith("status "), STILL_DIFFERENT[name]


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
def test_a_project_checks_types_itself_and_leaves_values_to_the_model(client):
    """The two bodies a project's Responses has, for fields that were not recorded as well as those that were."""
    for field, wrong, said in (
        ("store", 1, "Expected boolean, got Number"),
        ("parallel_tool_calls", "x", "Expected boolean, got String"),
        ("user", [], "Expected string, got Array"),
    ):
        sent = {"model": "gpt-demo", "input": "hello", field: wrong}
        error = client.post(f"{PROJECT_V1}/responses", headers=API_HEADERS, json=sent).json()["error"]
        assert (error["code"], error["param"], error["details"][0]["message"]) == ("invalid_payload", field, said)
    for field, wrong, code in (
        ("top_p", 2, "decimal_above_max_value"),
        ("temperature", -1, "decimal_below_min_value"),
        ("truncation", "middle", "invalid_value"),
    ):
        sent = {"model": "gpt-demo", "input": "hello", field: wrong}
        error = client.post(f"{PROJECT_V1}/responses", headers=API_HEADERS, json=sent).json()["error"]
        assert (error["code"], error["param"]) == (code, field) and error["request_id"]


@pytest.mark.contract("AOAI-CHAT")
def test_a_field_the_service_takes_is_refused_in_the_simulators_words(client):
    """Live would not call it unknown, so the refusal says whose it is."""
    for path in (CHAT_PATH, f"{V1}/chat/completions"):
        sent = {"model": "gpt-demo", "messages": [{"role": "user", "content": "hi"}], "logprobs": True}
        error = client.post(path, headers=API_HEADERS, json=sent).json()["error"]
        assert (error["param"], error["code"]) == ("logprobs", "parameter_not_supported")


@pytest.mark.contract("AOAI-EMBEDDINGS")
def test_a_body_that_is_not_json_is_refused_wherever_the_parser_stopped(client):
    headers = {**API_HEADERS, "content-type": "application/json"}
    for path, status in ((EMBEDDINGS_PATH, 400), (CHAT_PATH, 400), (f"{V1}/embeddings", 404)):
        for raw in (b"", b"{", b"\n{'a'", b'{"a": NaN}', b"[" * 100_000, b'{"a": "\\ud800"}', b"\xff"):
            refused = client.post(path, headers=headers, content=raw)
            assert refused.status_code == status and refused.json()["error"]["message"], (path, raw[:9])


@pytest.mark.contract("MODEL-INFERENCE-CONTRACT")
def test_another_publishers_model_is_told_apart_by_its_name(make_client):
    """Azure OpenAI's own words for an Azure OpenAI model, and the service's for any other."""
    others = dict.fromkeys(("Phi-4", "Mistral-Large-3", "Llama-4"), "unrecognized_request_argument")
    for model, code in {"gpt-5.6-luna": "unknown_parameter", "gpt-4o-mini": None, **others}.items():
        config = base_config()
        config["deployments"][0]["model"] = model
        sent = {"model": "gpt-demo", "messages": [{"role": "user", "content": "hi"}], "no_such_field": 1}
        refused = make_client(config).post(f"{V1}/chat/completions", headers=API_HEADERS, json=sent)
        assert (refused.status_code, refused.json()["error"]["code"]) == (400, code), model
