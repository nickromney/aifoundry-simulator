from __future__ import annotations

import json

import pytest

from tests.conftest import API_HEADERS, CHAT_PATH, base_config, chat_body


@pytest.mark.contract("AOAI-CHAT", "MODEL-DEPLOYMENT-IDENTITY")
def test_azure_chat_completion(client):
    response = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Say hello"))
    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "chat.completion"
    assert payload["model"] == "gpt-demo"
    assert "Say hello" in payload["choices"][0]["message"]["content"]
    usage = payload["usage"]
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"] > 0
    assert response.headers["x-ms-region"] == "local-simulator"
    assert "x-request-id" in response.headers


@pytest.mark.contract("AOAI-AUTH")
def test_missing_key_rejected(client):
    response = client.post(CHAT_PATH, json=chat_body("hello"))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "401"


@pytest.mark.contract("AOAI-AUTH")
def test_invalid_key_rejected(client):
    response = client.post(CHAT_PATH, headers={"api-key": "wrong"}, json=chat_body("hello"))
    assert response.status_code == 401


@pytest.mark.contract("AOAI-AUTH")
def test_management_key_is_not_valid_for_data_plane(client):
    response = client.post(
        CHAT_PATH, headers={"X-Foundry-Admin-Key": "local-foundry-admin-key"}, json=chat_body("hello")
    )
    assert response.status_code == 401


@pytest.mark.contract("AOAI-AUTH")
def test_bearer_token_accepted(client):
    response = client.post(
        CHAT_PATH,
        headers={"Authorization": "Bearer local-foundry-key-alpha"},
        json=chat_body("hello"),
    )
    assert response.status_code == 200


@pytest.mark.contract("AOAI-AUTH")
def test_anonymous_mode(make_client):
    document = base_config()
    document["auth"] = {"api_keys": [], "allow_anonymous": True}
    anonymous_client = make_client(document)
    response = anonymous_client.post(CHAT_PATH, json=chat_body("hello"))
    assert response.status_code == 200


@pytest.mark.contract("AOAI-API-VERSION-REQUIRED")
def test_api_version_required(client):
    response = client.post(
        "/openai/deployments/gpt-demo/chat/completions", headers=API_HEADERS, json=chat_body("hello")
    )
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "404", "message": "Resource not found"}}
    # A version is taken if it is a date Azure OpenAI could have had; the released ones are not listed here.
    for version, status in {
        "2024-10-21": 200,
        "2025-04-01-preview": 200,
        "2023-05-15": 200,
        "2022-12-01": 404,
        "2099-01-01": 404,
        "1999-01-01": 404,
        "v1": 404,
        "2024-10-21-beta": 404,
    }.items():
        path = f"/openai/deployments/gpt-demo/chat/completions?api-version={version}"
        assert client.post(path, headers=API_HEADERS, json=chat_body("hello")).status_code == status, version


@pytest.mark.contract("AOAI-DEPLOYMENT-NOT-FOUND")
def test_unknown_deployment_404(client):
    response = client.post(
        "/openai/deployments/nope/chat/completions?api-version=2024-10-21",
        headers=API_HEADERS,
        json=chat_body("hello"),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "DeploymentNotFound"


@pytest.mark.contract("AOAI-OPERATION-MISMATCH")
def test_chat_on_embeddings_deployment_rejected(client):
    response = client.post(
        "/openai/deployments/text-embedding-demo/chat/completions?api-version=2024-10-21",
        headers=API_HEADERS,
        json=chat_body("hello"),
    )
    assert response.status_code == 400
    assert response.json() == {"error": {"message": "The requested operation is unsupported."}}


@pytest.mark.contract("AOAI-CHAT")
def test_messages_required(client):
    response = client.post(CHAT_PATH, headers=API_HEADERS, json={"messages": []})
    assert response.status_code == 400
    assert response.json()["error"]["param"] == "messages"


@pytest.mark.contract("AOAI-CHAT")
def test_invalid_json_body(client):
    response = client.post(CHAT_PATH, headers=API_HEADERS, content=b"{broken")
    assert response.status_code == 400


@pytest.mark.contract("AOAI-CHAT")
def test_max_tokens_truncates(client):
    response = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello", max_tokens=5))
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["choices"][0]["message"]["content"]) <= 5 * 4
    assert payload["usage"]["completion_tokens"] <= 5


@pytest.mark.contract("AOAI-CHAT")
def test_stop_sequence_changes_completion_and_finish_reason(client):
    response = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello", stop="This deterministic"))
    assert response.status_code == 200
    choice = response.json()["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert "This deterministic" not in choice["message"]["content"]


@pytest.mark.contract("AOAI-CHAT")
def test_token_limit_precedes_later_stop_sequence(client):
    response = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello", max_tokens=1, stop="locally"))
    assert response.status_code == 200
    choice = response.json()["choices"][0]
    assert choice["message"]["content"] == "Simu"
    assert choice["finish_reason"] == "length"
    assert response.json()["usage"]["completion_tokens"] == 1


@pytest.mark.contract("AOAI-CHAT", "MODEL-INFERENCE-CONTRACT", "V1-RESPONSES")
@pytest.mark.parametrize("role", [[], {}])
@pytest.mark.parametrize(
    "path,field,status",
    [
        (CHAT_PATH, "messages", 400),
        # An Azure OpenAI model answers there as it does on the account.
        ("/models/chat/completions?api-version=2024-05-01-preview", "messages", 400),
        ("/openai/v1/responses", "input", 400),
    ],
)
def test_invalid_role_returns_validation_error(client, role, path, field, status):
    response = client.post(
        path, headers=API_HEADERS, json={"model": "gpt-demo", field: [{"role": role, "content": "hello"}]}
    )
    assert response.status_code == status


@pytest.mark.contract("AOAI-CHAT")
def test_cache_options_are_isolated_with_deployment_capacity(make_client):
    config = base_config()
    config["semantic_cache"]["max_entries"] = 2
    client = make_client(config)
    for limit in (1, 2, 3):
        response = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello", max_tokens=limit))
        assert response.headers["x-semantic-cache"] == "miss"
        assert len(response.json()["choices"][0]["message"]["content"]) == limit * 4
    cache = client.app.state.foundry.semantic_cache
    assert cache.snapshot()["entries"] == 2
    assert cache.snapshot()["evictions"] == 1
    hit = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello", max_tokens=3))
    assert hit.headers["x-semantic-cache"] == "hit"
    evicted = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello", max_tokens=1))
    assert evicted.headers["x-semantic-cache"] == "miss"


@pytest.mark.contract("AOAI-CHAT")
def test_unsupported_chat_feature_is_explicit(client):
    response = client.post(
        CHAT_PATH,
        headers=API_HEADERS,
        json=chat_body("hello", tools=[{"type": "file_search"}]),
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "parameter_not_supported"
    for field, value in {"logprobs": True, "modalities": ["audio"], "functions": []}.items():
        refused = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello", **{field: value}))
        assert refused.json()["error"]["code"] == "parameter_not_supported", field


@pytest.mark.contract("AOAI-CHAT-STREAM")
def test_streaming_sse(client):
    response = client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("Stream please", stream=True))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text.rstrip().endswith("data: [DONE]")
    verdict, first_chunk = (json.loads(part.split("\n")[0]) for part in response.text.split("data: ")[1:3])
    # As live: the prompt's verdict alone, with no id, then the role with empty content.
    assert (verdict["id"], verdict["object"], verdict["choices"]) == ("", "", [])
    assert verdict["prompt_filter_results"][0]["prompt_index"] == 0
    assert first_chunk["object"] == "chat.completion.chunk"
    assert first_chunk["usage"] is None
    assert first_chunk["choices"][0]["delta"] == {"role": "assistant", "content": "", "refusal": None}
    assert first_chunk["choices"][0]["content_filter_results"] == {}


@pytest.mark.contract("AOAI-CHAT-STREAM")
def test_streaming_include_usage(client):
    response = client.post(
        CHAT_PATH,
        headers=API_HEADERS,
        json=chat_body("Stream with usage", stream=True, stream_options={"include_usage": True}),
    )
    assert response.status_code == 200
    assert '"usage"' in response.text


@pytest.mark.contract("V1-CHAT")
def test_v1_chat_routes_model_to_deployment(client):
    response = client.post(
        "/openai/v1/chat/completions",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "messages": [{"role": "user", "content": "hello v1"}]},
    )
    assert response.status_code == 200
    assert response.json()["model"] == "gpt-demo"


@pytest.mark.contract("V1-CHAT")
def test_v1_unknown_model_404(client):
    response = client.post(
        "/openai/v1/chat/completions",
        headers=API_HEADERS,
        json={"model": "missing", "messages": [{"role": "user", "content": "hello"}]},
    )
    # The body a live v1 route returned on 11 December 2026, with no x-ms-error-code.
    assert response.status_code == 404
    assert response.json() == {"error": {"type": "invalid_request_error", **_DEPLOYMENT_NOT_FOUND}}
    assert "x-ms-error-code" not in response.headers
    embeddings = client.post("/openai/v1/embeddings", headers=API_HEADERS, json={"model": "missing", "input": "x"})
    assert (embeddings.status_code, embeddings.json()) == (404, {"error": _DEPLOYMENT_NOT_FOUND})


_DEPLOYMENT_NOT_FOUND = {
    "code": "DeploymentNotFound",
    "message": "The API deployment for this resource does not exist. If you created the deployment within "
    "the last 5 minutes, please wait a moment and try again.",
}


@pytest.mark.contract("V1-CHAT")
def test_v1_model_required(client):
    response = client.post(
        "/openai/v1/chat/completions",
        headers=API_HEADERS,
        json={"messages": [{"role": "user", "content": "hello"}]},
    )
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Missed model deployment"


@pytest.mark.contract("V1-MODELS")
def test_v1_models_lists_deployments(client):
    response = client.get("/openai/v1/models", headers=API_HEADERS)
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()["data"]}
    assert ids == {"gpt-demo", "gpt-nofilter", "text-embedding-demo"}


@pytest.mark.contract("V1-MODELS")
def test_v1_get_model(client):
    response = client.get("/openai/v1/models/gpt-demo", headers=API_HEADERS)
    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "gpt-demo"
    assert payload["object"] == "model"
    assert isinstance(payload["created"], int)
    assert payload["owned_by"] == "aifoundry-simulator"
    assert "capabilities" not in payload
    missing = client.get("/openai/v1/models/none", headers=API_HEADERS)
    assert missing.status_code == 404


@pytest.mark.contract("V1-RESPONSES")
def test_v1_responses(client):
    response = client.post(
        "/openai/v1/responses",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "input": "Answer briefly"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "response"
    assert payload["status"] == "completed"
    assert payload["output"][0]["content"][0]["type"] == "output_text"
    assert payload["usage"]["total_tokens"] > 0


@pytest.mark.contract("V1-RESPONSES", "V1-RESPONSES-STREAM")
def test_v1_responses_streaming(client):
    response = client.post(
        "/openai/v1/responses",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "input": "hi", "stream": True},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "event: response.created" in response.text
    assert "event: response.in_progress" in response.text
    assert "event: response.output_text.delta" in response.text
    assert "event: response.completed" in response.text

    content_part = next(
        block for block in response.text.split("\n\n") if block.startswith("event: response.content_part.added")
    )
    assert json.loads(content_part.split("data: ", 1)[1])["item_id"].startswith("msg_")

    incomplete = client.post(
        "/openai/v1/responses",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "input": "hi", "stream": True, "max_output_tokens": 16},
    )
    assert "event: response.incomplete" in incomplete.text
    assert "event: response.completed" not in incomplete.text


@pytest.mark.contract("V1-RESPONSES", "V1-RESPONSES-LIFECYCLE")
def test_v1_responses_lifecycle(client):
    created = client.post(
        "/openai/v1/responses",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "input": "remember this"},
    )
    response_id = created.json()["id"]
    retrieved = client.get(f"/openai/v1/responses/{response_id}", headers=API_HEADERS)
    assert retrieved.status_code == 200
    assert retrieved.json()["id"] == response_id
    items = client.get(f"/openai/v1/responses/{response_id}/input_items", headers=API_HEADERS)
    assert items.status_code == 200
    assert items.json()["data"][0]["content"][0]["text"] == "remember this"
    cancelled = client.post(f"/openai/v1/responses/{response_id}/cancel", headers=API_HEADERS)
    assert cancelled.status_code == 400
    assert cancelled.json()["error"]["code"] == "response_not_in_progress"
    deleted = client.delete(f"/openai/v1/responses/{response_id}", headers=API_HEADERS)
    assert deleted.json() == {"id": response_id, "object": "response.deleted", "deleted": True}
    assert client.get(f"/openai/v1/responses/{response_id}", headers=API_HEADERS).status_code == 404


@pytest.mark.contract("V1-RESPONSES", "V1-RESPONSES-LIFECYCLE")
def test_v1_responses_reject_agent_state_and_unstored_response(client):
    unsupported = client.post(
        "/openai/v1/responses",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "input": "hello", "background": True},
    )
    assert unsupported.status_code == 400
    assert unsupported.json()["error"]["code"] == "parameter_not_supported"
    hosted = client.post(
        "/openai/v1/responses",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "input": "hello", "tools": [{"type": "code_interpreter"}]},
    )
    assert hosted.json()["error"]["code"] == "parameter_not_supported"
    unstored = client.post(
        "/openai/v1/responses",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "input": "hello", "store": False},
    )
    response_id = unstored.json()["id"]
    assert client.get(f"/openai/v1/responses/{response_id}", headers=API_HEADERS).status_code == 404


@pytest.mark.contract("MODELS-API-CHAT")
def test_model_inference_surface(client):
    response = client.post(
        "/models/chat/completions?api-version=2024-05-01-preview",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert response.status_code == 200
    assert response.json()["model"] == "gpt-demo"
    missing_version = client.post(
        "/models/chat/completions",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "messages": [{"role": "user", "content": "hello"}]},
    )
    assert missing_version.status_code == 200
    for version in ("2025-04-01", "2024-05-01", ""):
        refused = client.post(
            f"/models/chat/completions?api-version={version}",
            headers=API_HEADERS,
            json={"model": "gpt-demo", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert refused.status_code == 404, version
        assert refused.json() == {"error": {"code": "404", "message": "Resource not found"}}, version


@pytest.mark.contract("MODELS-API-CHAT", "MODEL-INFERENCE-CONTRACT")
def test_model_inference_extra_parameters_are_not_silent(make_client):
    # Another publisher's model: an Azure OpenAI one takes there what it takes on the account.
    config = base_config()
    config["deployments"][0]["model"] = "Mistral-Large-3"
    client = make_client(config)
    response = client.post(
        "/models/chat/completions?api-version=2024-05-01-preview",
        headers=API_HEADERS,
        json={
            "model": "gpt-demo",
            "messages": [{"role": "user", "content": "hello"}],
            "response_format": {"type": "json_object"},
        },
    )
    assert response.status_code == 422
    # The service takes it, so the refusal says it is the simulator's.
    (detail,) = response.json()["error"]["details"]
    assert (detail["loc"], detail["input"]) == (["body", "response_format"], {"type": "json_object"})
    assert "not supported by the simulator" in detail["msg"]
    body_header = client.post(
        "/models/chat/completions?api-version=2024-05-01-preview",
        headers=API_HEADERS,
        json={
            "model": "gpt-demo",
            "messages": [{"role": "user", "content": "hello"}],
            "extra-parameters": "drop",
        },
    )
    assert body_header.status_code == 422
    openai_only = client.post(
        "/models/chat/completions?api-version=2024-05-01-preview",
        headers=API_HEADERS,
        json={
            "model": "gpt-demo",
            "messages": [{"role": "user", "content": "hello"}],
            "user": "end-user-1",
        },
    )
    assert openai_only.status_code == 422
    assert openai_only.json()["error"]["details"][0]["loc"] == ["body", "user"]
    # Live refused the field whatever the header said.
    for value in ("drop", "pass-through", "nonsense"):
        refused = client.post(
            "/models/chat/completions?api-version=2024-05-01-preview",
            headers={**API_HEADERS, "extra-parameters": value},
            json={"model": "gpt-demo", "messages": [{"role": "user", "content": "hello"}], "no_such_field": 1},
        )
        assert refused.status_code == 422, value


@pytest.mark.contract("MODELS-API-CHAT", "MODEL-INFERENCE-CONTRACT")
def test_model_inference_must_be_told_which_deployment(client):
    """Even where one could answer: live refused embeddings with no ``model`` though it had one such deployment."""
    for path, body, status in (
        ("embeddings", {"input": "hello"}, 404),
        ("chat/completions", {"messages": [{"role": "user", "content": "hello"}]}, 400),
    ):
        for named in ({}, {"model": ""}):
            response = client.post(f"/models/{path}", headers=API_HEADERS, json={**body, **named})
            assert response.status_code == status, (path, named)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (CHAT_PATH, chat_body("Stream please", stream=True)),
        ("/openai/v1/responses", {"model": "gpt-demo", "input": "hi", "stream": True}),
    ],
)
def test_streaming_stays_on_the_event_loop(client, monkeypatch, path, body):
    """Starlette runs a plain iterator in its thread pool, one hop per SSE event.

    That hop cost more than the rest of the request, so a stream's events are sent from the
    event loop (app/wire.py:RenderedStream). This fails if one goes back to a plain iterator.
    """

    async def no_thread_pool(*args, **kwargs):
        raise AssertionError("a streamed response went through the thread pool")

    monkeypatch.setattr("starlette.concurrency.anyio.to_thread.run_sync", no_thread_pool)
    response = client.post(path, headers=API_HEADERS, json=body)
    assert response.status_code == 200
    assert response.text.count("data: ") >= 4


def test_chat_cache_key_covers_every_option_that_shapes_the_answer():
    """The key is pinned byte for byte: changing it would strand every entry cached before the change."""
    from dataclasses import fields
    from typing import Any

    from app.pipeline import _ChatWire

    assert _ChatWire(max_tokens=None, stop=None).cache_options() == '{"max_tokens":null,"stop":null}'
    assert _ChatWire(max_tokens=5, stop=["a", "b"]).cache_options() == '{"max_tokens":5,"stop":["a","b"]}'
    full = _ChatWire(max_tokens=5, stop="x", response_format={"type": "json_object"}, service_tier="flex")
    assert full.cache_options() == (
        '{"max_tokens":5,"response_format":{"type":"json_object"},"service_tier":"flex","stop":"x"}'
    )
    # Every field of the wire format changes the key, except the tool call: a
    # request that declares tools is never cached at all.
    base: dict[str, Any] = {
        "max_tokens": 1,
        "stop": "a",
        "response_format": {"type": "text"},
        "service_tier": "default",
        "reasoning_effort": "low",
    }
    other: dict[str, Any] = {
        "max_tokens": 2,
        "stop": "b",
        "response_format": {"type": "json_object"},
        "service_tier": "flex",
        "reasoning_effort": "high",
    }
    assert {field.name for field in fields(_ChatWire)} == {*base, "tool_call"}
    for name in base:
        assert _ChatWire(**{**base, name: other[name]}).cache_options() != _ChatWire(**base).cache_options(), name


def test_a_json_answer_and_a_plain_answer_do_not_share_a_cache_entry(client):
    body = chat_body("What is the capital of France?")
    plain = client.post(CHAT_PATH, headers=API_HEADERS, json=body)
    assert plain.headers["x-semantic-cache"] == "miss"
    as_json = client.post(CHAT_PATH, headers=API_HEADERS, json={**body, "response_format": {"type": "json_object"}})
    assert as_json.headers["x-semantic-cache"] == "miss"
    assert as_json.json()["choices"][0]["message"]["content"].startswith("{")
    again = client.post(CHAT_PATH, headers=API_HEADERS, json={**body, "response_format": {"type": "json_object"}})
    assert again.headers["x-semantic-cache"] == "hit"
    assert again.json()["choices"][0]["message"]["content"] == as_json.json()["choices"][0]["message"]["content"]
