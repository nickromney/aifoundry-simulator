"""Function calling, structured output, Responses state and the smaller v1 inputs.

No model decides anything here: a tool is called when ``tool_choice`` or a
``[simulate:tool_call=...]`` trigger makes it certain, and structured output
is the smallest value that fits the schema (app/tools.py).
"""

from __future__ import annotations

import json

import pytest

from tests.conftest import API_HEADERS, CHAT_PATH, CS_VERSION, base_config, chat_body

V1 = "/openai/v1"
WEATHER = {
    "name": "get_weather",
    "description": "Weather for a city",
    "parameters": {
        "type": "object",
        "properties": {
            "city": {"type": "string"},
            "unit": {"type": "string", "enum": ["celsius", "fahrenheit"]},
            "days": {"type": "integer", "minimum": 1},
            "note": {"type": "string"},
        },
        "required": ["city", "unit", "days"],
    },
}
CHAT_TOOLS = [{"type": "function", "function": WEATHER}, {"type": "function", "function": {"name": "noop"}}]
RESPONSE_TOOLS = [{"type": "function", **WEATHER}]


def chat(client, prompt="hello", **extra):
    return client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body(prompt, **extra))


def respond(client, **body):
    return client.post(f"{V1}/responses", headers=API_HEADERS, json={"model": "gpt-demo", **body})


def events(response) -> list[dict]:
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]


@pytest.mark.contract("AOAI-CHAT-TOOLS")
def test_chat_calls_a_tool_only_when_the_request_makes_it_certain(client):
    plain = chat(client, "What is the weather?", tools=CHAT_TOOLS).json()["choices"][0]
    assert plain["finish_reason"] == "stop" and "tool_calls" not in plain["message"]

    forced = chat(
        client, tools=CHAT_TOOLS, tool_choice={"type": "function", "function": {"name": "get_weather"}}
    ).json()["choices"][0]
    assert forced["finish_reason"] == "tool_calls"
    assert forced["message"]["content"] is None
    call = forced["message"]["tool_calls"][0]
    assert call["type"] == "function" and call["id"].startswith("call_")
    assert call["function"]["name"] == "get_weather"
    # Arguments are the smallest value that fits the schema: required fields only.
    assert json.loads(call["function"]["arguments"]) == {"city": "", "unit": "celsius", "days": 1}

    required = chat(client, tools=CHAT_TOOLS, tool_choice="required").json()["choices"][0]
    assert required["message"]["tool_calls"][0]["function"]["name"] == "get_weather"

    triggered = chat(
        client, 'Weather? [simulate:tool_call=get_weather:{"city":"Paris","unit":"celsius","days":2}]', tools=CHAT_TOOLS
    ).json()["choices"][0]
    assert json.loads(triggered["message"]["tool_calls"][0]["function"]["arguments"])["city"] == "Paris"
    bare = chat(client, "[simulate:tool_call=noop]", tools=CHAT_TOOLS).json()["choices"][0]
    assert bare["message"]["tool_calls"][0]["function"] == {"name": "noop", "arguments": "{}"}

    for prompt, extra in (
        ("[simulate:tool_call=get_weather]", {"tools": CHAT_TOOLS, "tool_choice": "none"}),
        ("[simulate:tool_call=undeclared]", {"tools": CHAT_TOOLS}),
    ):
        assert "tool_calls" not in chat(client, prompt, **extra).json()["choices"][0]["message"], extra


@pytest.mark.contract("AOAI-CHAT-TOOLS")
def test_chat_answers_from_a_tool_result_and_streams_a_call(client):
    call = {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}
    messages = [
        {"role": "user", "content": "Weather in Paris?"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "call_1", "content": "18C and sunny"},
    ]
    answer = client.post(CHAT_PATH, headers=API_HEADERS, json={"messages": messages, "tools": CHAT_TOOLS})
    choice = answer.json()["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert 'The tool returned: "18C and sunny"' in choice["message"]["content"]

    stream = chat(client, tools=CHAT_TOOLS, tool_choice="required", stream=True)
    deltas = [chunk["choices"][0] for chunk in events(stream) if chunk["choices"]]
    # As live: the role, the call's id and its name arrive together.
    assert deltas[0]["delta"]["role"] == "assistant" and deltas[0]["delta"]["content"] is None
    opening = deltas[0]["delta"]["tool_calls"][0]
    assert opening["index"] == 0 and opening["function"] == {"name": "get_weather", "arguments": ""}
    pieces = [d["delta"]["tool_calls"][0]["function"]["arguments"] for d in deltas[1:-1]]
    assert json.loads("".join(pieces)) == {"city": "", "unit": "celsius", "days": 1}
    assert deltas[-1]["finish_reason"] == "tool_calls"


@pytest.mark.contract("AOAI-CHAT-TOOLS")
def test_chat_tool_requests_are_validated_and_never_cached(client):
    for extra in (
        {"tools": "get_weather"},
        {"tools": [{"type": "function", "function": {}}]},
        {"tools": CHAT_TOOLS, "tool_choice": {"type": "function", "function": {"name": "absent"}}},
        {"tool_choice": "required"},
        {"tools": CHAT_TOOLS, "tool_choice": "sometimes"},
        {"tools": CHAT_TOOLS, "parallel_tool_calls": "yes"},
    ):
        assert chat(client, **extra).status_code == 400, extra
    orphan = client.post(CHAT_PATH, headers=API_HEADERS, json={"messages": [{"role": "tool", "content": "x"}]})
    assert orphan.status_code == 400

    # gpt-demo caches chat answers; a request that declares tools takes no part.
    first, second = chat(client, "cache me", tools=CHAT_TOOLS), chat(client, "cache me", tools=CHAT_TOOLS)
    assert "x-semantic-cache" not in first.headers and "x-semantic-cache" not in second.headers


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
def test_chat_structured_output_is_json_that_fits_the_schema(client):
    as_object = chat(client, "Give me JSON", response_format={"type": "json_object"}).json()["choices"][0]
    assert json.loads(as_object["message"]["content"]) == {
        "simulated": True,
        "model": "gpt-demo",
        "prompt": "Give me JSON",
    }
    schema = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "author": {"$ref": "#/$defs/person"},
            "score": {"anyOf": [{"type": "number"}, {"type": "null"}]},
            "draft": {"type": "boolean"},
            "kind": {"const": "post"},
        },
        "required": ["title", "tags", "author", "score", "draft", "kind"],
        "$defs": {"person": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    }
    fitted = chat(
        client,
        response_format={"type": "json_schema", "json_schema": {"name": "post", "schema": schema, "strict": True}},
    ).json()["choices"][0]
    assert fitted["finish_reason"] == "stop"
    assert json.loads(fitted["message"]["content"]) == {
        "title": "",
        "tags": [""],
        "author": {"name": ""},
        "score": 0,
        "draft": False,
        "kind": "post",
    }
    assert (
        "Simulated completion"
        in chat(client, response_format={"type": "text"}).json()["choices"][0]["message"]["content"]
    )
    for bad in ({"type": "yaml"}, {"type": "json_schema"}, {"type": "json_schema", "json_schema": {"name": 1}}, "json"):
        assert chat(client, response_format=bad).status_code == 400, bad


@pytest.mark.contract("V1-RESPONSES-TOOLS")
def test_responses_call_a_function_and_take_its_output(client):
    called = respond(client, input="Weather?", tools=RESPONSE_TOOLS, tool_choice="required").json()
    item = called["output"][0]
    assert item["type"] == "function_call" and item["status"] == "completed"
    assert item["name"] == "get_weather" and item["call_id"].startswith("call_")
    assert json.loads(item["arguments"]) == {"city": "", "unit": "celsius", "days": 1}
    assert called["output_text"] == "" and called["status"] == "completed"
    assert called["tools"] == RESPONSE_TOOLS and called["tool_choice"] == "required"

    answered = respond(
        client,
        previous_response_id=called["id"],
        input=[{"type": "function_call_output", "call_id": item["call_id"], "output": "18C and sunny"}],
        tools=RESPONSE_TOOLS,
    ).json()
    assert 'The tool returned: "18C and sunny"' in answered["output_text"]

    # The same exchange with the call sent back as input instead of chained.
    replayed = respond(
        client,
        input=[
            {"role": "user", "content": "Weather?"},
            {"type": "function_call", "call_id": "call_9", "name": "get_weather", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_9", "output": "rain"},
        ],
    ).json()
    assert 'The tool returned: "rain"' in replayed["output_text"]

    named = respond(client, input="[simulate:tool_call=get_weather]", tools=RESPONSE_TOOLS, tool_choice="none").json()
    assert named["output"][0]["type"] == "message"


@pytest.mark.contract("V1-RESPONSES-TOOLS")
def test_responses_stream_a_function_call_and_structured_text(client):
    stream = respond(
        client, input="x", tools=RESPONSE_TOOLS, tool_choice={"type": "function", "name": "get_weather"}, stream=True
    )
    seen = events(stream)
    kinds = [event["type"] for event in seen]
    assert kinds[:3] == ["response.created", "response.in_progress", "response.output_item.added"]
    assert "response.function_call_arguments.delta" in kinds
    assert kinds[-3:] == ["response.function_call_arguments.done", "response.output_item.done", "response.completed"]
    assert [event["sequence_number"] for event in seen] == list(range(len(seen)))
    done = seen[-3]
    assert "".join(e["delta"] for e in seen if e["type"].endswith("arguments.delta")) == done["arguments"]

    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    structured = respond(
        client, input="x", text={"format": {"type": "json_schema", "name": "check", "schema": schema}}
    ).json()
    assert json.loads(structured["output_text"]) == {"ok": False}
    assert structured["text"]["format"]["name"] == "check"
    as_object = respond(client, input="x", text={"format": {"type": "json_object"}}).json()
    assert json.loads(as_object["output_text"])["simulated"] is True


@pytest.mark.contract("V1-RESPONSES-CHAINING")
def test_a_response_continues_from_a_stored_one(client):
    first = respond(client, input="My name is Ada.", instructions="Be brief.").json()
    second = respond(client, input="What is my name?", previous_response_id=first["id"]).json()
    assert second["previous_response_id"] == first["id"]
    # The earlier turn and its answer are in the prompt; the earlier instructions are not.
    alone = respond(client, input="What is my name?").json()
    assert second["usage"]["input_tokens"] > alone["usage"]["input_tokens"] + first["usage"]["output_tokens"] - 1
    third = respond(client, input="And again?", previous_response_id=second["id"]).json()
    assert third["usage"]["input_tokens"] > second["usage"]["input_tokens"]

    missing = respond(client, input="x", previous_response_id="resp_absent")
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "previous_response_not_found"
    unstored = respond(client, input="x", store=False).json()
    assert respond(client, input="x", previous_response_id=unstored["id"]).status_code == 400
    both = respond(client, input="x", previous_response_id=first["id"], conversation="conv_x")
    assert both.status_code == 400


@pytest.mark.contract("V1-CONVERSATIONS")
def test_conversation_lifecycle_and_items(client):
    def call(method, path, **kwargs):
        return client.request(method, f"{V1}/conversations{path}", headers=API_HEADERS, **kwargs)

    created = call(
        "POST", "", json={"metadata": {"topic": "demo"}, "items": [{"role": "user", "content": "First"}]}
    ).json()
    conversation_id = created["id"]
    assert created["object"] == "conversation" and created["metadata"] == {"topic": "demo"}
    assert conversation_id.startswith("conv_") and isinstance(created["created_at"], int)
    assert call("GET", f"/{conversation_id}").json() == created
    updated = call("POST", f"/{conversation_id}", json={"metadata": {"topic": "changed"}}).json()
    assert updated["metadata"] == {"topic": "changed"}

    added = call(
        "POST",
        f"/{conversation_id}/items",
        json={"items": [{"role": "user", "content": "Second"}, {"role": "user", "content": "Third"}]},
    ).json()
    assert added["object"] == "list" and len(added["data"]) == 2
    newest_first = call("GET", f"/{conversation_id}/items").json()
    texts = [item["content"][0]["text"] for item in newest_first["data"]]
    assert texts == ["Third", "Second", "First"] and newest_first["has_more"] is False
    page = call("GET", f"/{conversation_id}/items?order=asc&limit=2").json()
    assert [item["content"][0]["text"] for item in page["data"]] == ["First", "Second"] and page["has_more"] is True
    rest = call("GET", f"/{conversation_id}/items?order=asc&after={page['last_id']}").json()
    assert [item["content"][0]["text"] for item in rest["data"]] == ["Third"]

    item_id = page["first_id"]
    assert call("GET", f"/{conversation_id}/items/{item_id}").json()["id"] == item_id
    assert call("DELETE", f"/{conversation_id}/items/{item_id}").json()["id"] == conversation_id
    assert call("GET", f"/{conversation_id}/items/{item_id}").status_code == 404
    assert len(call("GET", f"/{conversation_id}/items").json()["data"]) == 2

    for bad in ("?order=sideways", "?limit=0", "?after=msg_absent"):
        assert call("GET", f"/{conversation_id}/items{bad}").status_code == 400, bad
    assert (
        call("POST", f"/{conversation_id}/items", json={"items": [{"role": "user", "content": "x"}] * 21}).status_code
        == 400
    )
    assert call("POST", "", json={"metadata": {"k": 1}}).status_code == 400

    assert call("DELETE", f"/{conversation_id}").json() == {
        "id": conversation_id,
        "object": "conversation.deleted",
        "deleted": True,
    }
    for method, path in (("GET", ""), ("DELETE", ""), ("GET", "/items"), ("POST", "/items"), ("POST", "")):
        gone = call(method, f"/{conversation_id}{path}", json={"items": [{"role": "user", "content": "x"}]})
        assert gone.status_code == 404 and gone.json()["error"]["code"] == "conversation_not_found"


@pytest.mark.contract("V1-CONVERSATIONS")
def test_responses_read_and_extend_a_conversation(client):
    conversation_id = client.post(f"{V1}/conversations", headers=API_HEADERS, json={}).json()["id"]
    first = respond(client, input="My name is Ada.", conversation=conversation_id).json()
    assert first["conversation"] == {"id": conversation_id}
    second = respond(client, input="What is my name?", conversation={"id": conversation_id}).json()
    assert second["usage"]["input_tokens"] > respond(client, input="What is my name?").json()["usage"]["input_tokens"]

    items = client.get(f"{V1}/conversations/{conversation_id}/items?order=asc", headers=API_HEADERS).json()["data"]
    assert [(item["type"], item["role"]) for item in items] == [("message", "user"), ("message", "assistant")] * 2
    assert items[1]["id"] == first["output"][0]["id"]

    missing = respond(client, input="x", conversation="conv_absent")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "conversation_not_found"
    # A blocked prompt adds nothing.
    assert respond(client, input="[simulate:violence=6]", conversation=conversation_id).status_code == 400
    assert len(client.get(f"{V1}/conversations/{conversation_id}/items", headers=API_HEADERS).json()["data"]) == 4


@pytest.mark.contract("V1-SERVICE-TIER")
def test_service_tier_is_validated_and_reported(client):
    assert "service_tier" not in chat(client).json()
    assert chat(client, service_tier="auto").json()["service_tier"] == "default"
    assert chat(client, service_tier="priority").json()["service_tier"] == "priority"
    assert respond(client, input="x", service_tier="flex").json()["service_tier"] == "flex"
    # Responses reports a tier whether or not one is named, as live does; chat only a named one.
    assert respond(client, input="x").json()["service_tier"] == "default"
    streamed = events(chat(client, "tiered stream", service_tier="priority", stream=True))
    # The prompt's verdict comes first, in a chunk with no id or tier, as live.
    assert {chunk.get("service_tier") for chunk in streamed if chunk["id"]} == {"priority"}
    assert chat(client, service_tier="turbo").status_code == 400
    assert respond(client, input="x", service_tier=1).status_code == 400


@pytest.mark.contract("V1-MODEL-ROUTER")
def test_model_auto_is_answered_by_the_first_chat_deployment(client, make_client):
    routed = client.post(f"{V1}/chat/completions", headers=API_HEADERS, json={"model": "auto", **chat_body("hi")})
    assert routed.status_code == 200 and routed.json()["model"] == "gpt-demo"
    assert respond(client, model="auto", input="hi").json()["model"] == "gpt-demo"
    # Not for embeddings, and a deployment that is itself named "auto" wins.
    embeddings = client.post(f"{V1}/embeddings", headers=API_HEADERS, json={"model": "auto", "input": "hi"})
    assert embeddings.status_code == 404

    document = base_config()
    document["deployments"] = [d for d in document["deployments"] if d["kind"] == "embeddings"]
    document["semantic_cache"]["enabled"] = False
    empty = make_client(document)
    none = empty.post(f"{V1}/chat/completions", headers=API_HEADERS, json={"model": "auto", **chat_body("hi")})
    assert none.status_code == 404 and none.json()["error"]["code"] == "DeploymentNotFound"


@pytest.mark.contract("V1-PROJECT-ENDPOINT")
def test_the_project_endpoint_serves_the_v1_api(client):
    base = "/api/projects/any-project/openai/v1"
    assert (
        client.get(f"{base}/models", headers=API_HEADERS).json()
        == client.get(f"{V1}/models", headers=API_HEADERS).json()
    )
    created = client.post(f"{base}/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": "hi"})
    assert created.status_code == 200
    # One resource behind every project name.
    other = client.get(f"/api/projects/other/openai/v1/responses/{created.json()['id']}", headers=API_HEADERS)
    assert other.status_code == 200
    assert client.get(f"{base}/models").status_code == 401
    assert client.get("/api/projects/any-project/agents", headers=API_HEADERS).status_code == 404
    assert client.get("/api/projects/a/b/openai/v1/models", headers=API_HEADERS).status_code == 404


@pytest.mark.contract("CS-PROTECTED-MATERIAL")
def test_protected_material_is_detected_only_by_its_trigger(client, make_client):
    path = f"/contentsafety/text:detectProtectedMaterial?{CS_VERSION}"
    clean = client.post(path, headers=API_HEADERS, json={"text": "An ordinary sentence."})
    assert clean.status_code == 200 and clean.json() == {"protectedMaterialAnalysis": {"detected": False}}
    found = client.post(path, headers=API_HEADERS, json={"text": "Lyrics here [simulate:protected-material]"})
    assert found.json() == {"protectedMaterialAnalysis": {"detected": True}}
    assert client.post(path, headers=API_HEADERS, json={}).status_code == 400
    assert client.post(path.split("?")[0], headers=API_HEADERS, json={"text": "x"}).status_code == 400
    assert client.post(path, json={"text": "x"}).status_code == 401

    document = base_config()
    document["content_safety"] = {"simulation_triggers": False}
    quiet = make_client(document)
    off = quiet.post(path, headers=API_HEADERS, json={"text": "[simulate:protected-material]"})
    assert off.json() == {"protectedMaterialAnalysis": {"detected": False}}
