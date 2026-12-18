"""Chat as each publisher's model checked it, where no recording says so.

tests/test_live_replies.py replays what was recorded on 17 and 18 December 2026
(tests/fixtures/live_refusals.json). These hold what the simulator infers from it.
"""

from __future__ import annotations

import pytest

from tests.conftest import API_HEADERS, CHAT_PATH, EMBEDDINGS_PATH, base_config

MODELS = "/models/chat/completions?api-version=2024-05-01-preview"
V1 = "/openai/v1"
ASK = [{"role": "user", "content": "hi"}]


@pytest.fixture
def served(make_client):
    def _served(model: str):
        config = base_config()
        config["deployments"][0]["model"] = model
        return make_client(config)

    return _served


def chat(client, path: str = MODELS, /, **fields):
    return client.post(path, headers=API_HEADERS, json={"model": "gpt-demo", "messages": ASK, **fields})


@pytest.mark.contract("MODEL-INFERENCE-CONTRACT")
def test_phi_reads_a_flag_as_its_validator_does(served):
    client = served("Phi-4-mini-instruct")
    for stream in (1, "true", "TRUE", "on", "yes"):
        answered = chat(client, stream=stream)
        assert answered.status_code == 200 and answered.headers["content-type"].startswith("text/event-stream")
    for stream in (0, "false", "off", "No"):
        assert chat(client, stream=stream).headers["content-type"] == "application/json"
    for stream in ("x", 2, 1.0, None, [], {}):
        for path in (MODELS, f"{V1}/chat/completions", CHAT_PATH):
            refused = chat(client, path, stream=stream)
            (detail,) = refused.json()["error"]["details"]
            assert (refused.status_code, detail["type"], detail["input"]) == (422, "bool_parsing", stream)


@pytest.mark.contract("MODEL-INFERENCE-CONTRACT")
def test_phi_takes_a_field_it_does_not_know_on_model_inference_alone(served):
    client = served("Phi-4-mini-instruct")
    assert chat(client, no_such_field=1).status_code == 200
    assert chat(client, f"{V1}/chat/completions", no_such_field=1).json()["error"]["code"] == (
        "unrecognized_request_argument"
    )
    # What it may act on and the simulator does not is still refused, so that nobody takes the answer for the real one.
    for ignored in ({"logprobs": True}, {"service_tier": "nonsense"}):
        assert chat(client, **ignored).json()["choices"][0]["logprobs"] is None
    (detail,) = chat(client, tools=[]).json()["error"]["details"]
    assert "not supported by the simulator" in detail["msg"]


@pytest.mark.contract("MODEL-INFERENCE-CONTRACT")
def test_phi_names_the_bound_a_number_passed(served):
    client = served("Phi-4-mini-instruct")
    for field, value, kind, key, bound in (
        ("temperature", 2.5, "less_than_equal", "le", 2.0),
        ("temperature", -1, "greater_than_equal", "ge", 0.0),
        ("top_p", 2, "less_than_equal", "le", 1.0),
    ):
        (detail,) = chat(client, **{field: value}).json()["error"]["details"]
        assert (detail["type"], detail["ctx"], detail["input"]) == (kind, {key: bound}, value)
        assert detail["msg"].endswith(f"than or equal to {bound:g}")
    assert chat(client, temperature=2).status_code == 200


@pytest.mark.contract("AOAI-CHAT")
def test_an_azure_openai_model_words_a_chat_refusal_alike_on_every_endpoint(client):
    for path in (CHAT_PATH, f"{V1}/chat/completions", MODELS):
        for fields, code, param in (
            ({"messages": []}, "empty_array", "messages"),
            ({"messages": {}}, "invalid_type", "messages"),
            ({"messages": [*ASK, {"role": "nobody", "content": "hi"}]}, "invalid_value", "messages[1].role"),
            ({"stream": 1}, "invalid_type", "stream"),
            ({"temperature": -1}, "decimal_below_min_value", "temperature"),
            ({"top_p": 2}, "decimal_above_max_value", "top_p"),
            ({"service_tier": "nonsense"}, "invalid_value", "service_tier"),
        ):
            error = chat(client, path, **fields).json()["error"]
            assert (error["code"], error["param"]) == (code, param), (path, fields)
    assert "<= 1, but got 2" in chat(client, top_p=2).json()["error"]["message"]


@pytest.mark.contract("AOAI-CHAT")
def test_a_role_live_takes_and_the_simulator_does_not_is_refused_as_the_simulators(client):
    error = chat(client, CHAT_PATH, messages=[{"role": "function", "name": "f", "content": "1"}]).json()["error"]
    assert (error["code"], error["param"]) == ("parameter_not_supported", "messages.0.role")


@pytest.mark.contract("MODEL-INFERENCE-CONTRACT")
def test_an_azure_openai_model_takes_on_model_inference_what_it_takes_on_the_account(client):
    answered = chat(client, response_format={"type": "json_object"}, max_completion_tokens=64)
    assert answered.status_code == 200
    assert answered.headers["x-ms-served-model"] == "gpt-4o-mini-2024-07-18"


@pytest.mark.contract("AOAI-EMBEDDINGS")
def test_embeddings_words_a_wrong_input_or_dimensions_as_live(client):
    for fields, message in (
        ({"input": 7}, "Invalid 'input': expected a string or token array."),
        ({"input": {}}, "Invalid 'input': expected a string or token array."),
        ({"dimensions": 0}, "Invalid value for 'dimensions' = 0. Must be greater than 0."),
        ({"dimensions": -3}, "Invalid value for 'dimensions' = -3. Must be greater than 0."),
        ({"dimensions": "8"}, "'8' is not of type 'integer' - 'dimensions'"),
        ({"dimensions": 1.5}, "1.5 is not of type 'integer' - 'dimensions'"),
    ):
        for path in (EMBEDDINGS_PATH, f"{V1}/embeddings"):
            sent = {"model": "text-embedding-demo", "input": ["pong"], **fields}
            error = client.post(path, headers=API_HEADERS, json=sent).json()["error"]
            assert error == {"message": message, "type": "invalid_request_error", "param": None, "code": None}
