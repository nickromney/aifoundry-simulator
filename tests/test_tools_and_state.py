"""Function calling, structured output, Responses state and the smaller v1 inputs.

No model decides anything here: a tool is called when ``tool_choice`` or a
``[simulate:tool_call=...]`` trigger makes it certain, and structured output
is the smallest value that fits the schema (app/tools.py).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from app.main import create_app
from tests.conftest import API_HEADERS, CHAT_PATH, CS_VERSION, base_config, chat, chat_body
from tests.conftest import sse_data_events as events

V1 = "/openai/v1"
PROJECT_V1 = "/api/projects/demo/openai/v1"  # Only a project serves conversations, as live.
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


def respond(client, **body):
    return client.post(f"{V1}/responses", headers=API_HEADERS, json={"model": "gpt-demo", **body})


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
        # Not strict: minItems and open objects are outside the strict subset, and legacy mode takes them.
        response_format={"type": "json_schema", "json_schema": {"name": "post", "schema": schema}},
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
    assert json.loads(item["arguments"]) == {"city": "", "unit": "celsius", "days": 1, "note": ""}
    assert called["output_text"] == "" and called["status"] == "completed"
    # As live reports a tool that did not say strict: closed, with every property required.
    sent: Any = WEATHER["parameters"]
    held = {**sent, "required": ["city", "unit", "days", "note"], "additionalProperties": False}
    assert called["tools"] == [{**RESPONSE_TOOLS[0], "parameters": held, "strict": True, "output_schema": None}]
    assert called["tool_choice"] == "required"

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

    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    structured = respond(
        client, input="x", text={"format": {"type": "json_schema", "name": "check", "schema": schema}}
    ).json()
    assert json.loads(structured["output_text"]) == {"ok": False}
    assert structured["text"]["format"]["name"] == "check"
    as_object = respond(client, input="x", text={"format": {"type": "json_object"}}).json()
    assert json.loads(as_object["output_text"])["simulated"] is True


# Each request field that carries a JSON Schema, as (send it, the error's param, code and name).
SCHEMA_FIELDS = {
    "chat response_format": (
        lambda client, schema, **extra: chat(
            client, response_format={"type": "json_schema", "json_schema": {"name": "s", "schema": schema}}, **extra
        ),
        "response_format",
        None,  # live names no code on chat
        "response_format 's'",
    ),
    "responses text.format": (
        lambda client, schema, **extra: respond(
            client,
            input="x",
            text={"format": {"type": "json_schema", "name": "s", "strict": False, "schema": schema}},
            **extra,
        ),
        "text.format.schema",
        "invalid_json_schema",
        "response_format 's'",
    ),
    "chat tool": (
        lambda client, schema, **extra: chat(
            client,
            tools=[{"type": "function", "function": {"name": "f", "parameters": schema}}],
            tool_choice="required",
            **extra,
        ),
        "tools[0].function.parameters",
        "invalid_function_parameters",
        "function 'f'",
    ),
    "responses tool": (
        lambda client, schema, **extra: respond(
            client,
            input="x",
            tools=[{"type": "function", "name": "f", "parameters": schema}],
            tool_choice={"type": "function", "name": "f"},
            **extra,
        ),
        "tools[0].parameters",
        "invalid_function_parameters",
        "function 'f'",
    ),
}

OBJECT = {"type": "object", "properties": {"a": {"type": "string"}}}
MALFORMED_SCHEMAS = [
    # The 500 the review found: an object inside 'required'.
    ({**OBJECT, "required": [{}]}, None, "{} is not of type 'string'"),
    ({**OBJECT, "required": "a"}, None, "'a' is not of type 'array'"),
    ({"type": "object", "properties": {"a": 1}}, "('properties', 'a')", "must be a JSON Schema object"),
    ({"type": "object", "properties": ["a"]}, "()", "'properties' must be an object"),
    ({"type": "array", "items": 3}, "('items',)", "must be a JSON Schema object"),
    ({**OBJECT, "$defs": {"x": "text"}}, "('$defs', 'x')", "must be a JSON Schema object"),
    ({**OBJECT, "definitions": []}, "()", "'definitions' must be an object"),
    ({"anyOf": "string"}, "()", "'anyOf' must be an array"),
    ({"type": 7}, "()", "'type' must be a string or an array of strings"),
    # Nested members are checked as deeply as the top ones.
    (
        {"type": "object", "properties": {"a": {"type": "array", "items": {"type": "object", "required": [1]}}}},
        None,
        "1 is not of type 'string'",
    ),
]


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
@pytest.mark.parametrize("field", sorted(SCHEMA_FIELDS))
@pytest.mark.parametrize(("schema", "context", "complaint"), MALFORMED_SCHEMAS)
@pytest.mark.parametrize("stream", [False, True])
def test_a_malformed_nested_schema_is_a_named_400_before_any_answer(client, field, schema, context, complaint, stream):
    send, param, code, name = SCHEMA_FIELDS[field]
    refused = send(client, schema, stream=stream)
    assert refused.status_code == 400, refused.text
    assert refused.headers["content-type"].startswith("application/json")
    error = refused.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["param"] == param and error["code"] == code
    where = "" if context is None else f"In context={context}, "
    assert error["message"].startswith(f"Invalid schema for {name}: {where}")
    assert complaint in error["message"]


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
@pytest.mark.parametrize("field", sorted(SCHEMA_FIELDS))
def test_a_schema_nested_past_the_walk_limit_is_refused_not_recursed(client, field):
    send, param, _, _ = SCHEMA_FIELDS[field]
    schema: dict = {"type": "string"}
    for _ in range(200):
        schema = {"type": "array", "items": schema}
    refused = send(client, {"type": "object", "properties": {"deep": schema}})
    assert refused.status_code == 400
    assert refused.json()["error"]["param"] == param
    assert "nested more than 64 levels" in refused.json()["error"]["message"]


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
@pytest.mark.parametrize("field", sorted(SCHEMA_FIELDS))
def test_a_loose_schema_is_still_answered_when_not_strict(client, field):
    send, _, _, _ = SCHEMA_FIELDS[field]
    loose = {
        "type": "object",
        "properties": {
            "z": {"type": "string", "minLength": 3},
            "a": {"type": "array", "items": True, "minItems": 9},
            "me": {"$ref": "#"},
            "far": {"$ref": "https://example.com/schema.json"},
            # Live took references that name nothing, or only each other.
            "none": {"$ref": "#/$defs/missing"},
            "loop": {"$ref": "#/$defs/x"},
        },
        "$defs": {"x": {"$ref": "#/$defs/x"}},
        "required": ["a", "z", "none", "loop"],
        "additionalProperties": True,
    }
    assert send(client, loose).status_code == 200


def strict_format(schema, name="s"):
    return {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}


def closed(properties, **extra):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
        **extra,
    }


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
def test_a_strict_schema_is_answered_in_property_order(client):
    # Properties z then a, required in the other order: the answer follows the properties.
    schema = {**closed({"z": {"type": "string"}, "a": {"type": "integer"}}), "required": ["a", "z"]}
    answer = chat(client, response_format=strict_format(schema)).json()["choices"][0]["message"]["content"]
    assert answer == '{"z":"","a":0}'
    text = respond(
        client, input="x", text={"format": {"type": "json_schema", "name": "s", "strict": True, "schema": schema}}
    ).json()["output_text"]
    assert text == '{"z":"","a":0}'
    # Microsoft's documented strict examples: definitions, root recursion and a nullable union.
    steps = closed(
        {"steps": {"type": "array", "items": {"$ref": "#/$defs/step"}}, "final_answer": {"type": "string"}},
        **{"$defs": {"step": closed({"explanation": {"type": "string"}, "output": {"type": "string"}})}},
    )
    ui = closed(
        {
            "type": {"type": "string", "enum": ["div", "button"]},
            "children": {"type": "array", "items": {"$ref": "#"}},
            "unit": {"type": ["string", "null"], "enum": ["F", "C"]},
            "item": {"anyOf": [closed({"name": {"type": "string"}}), {"type": "null"}]},
        }
    )
    for schema, expected in (
        (steps, {"steps": [], "final_answer": ""}),
        (ui, {"type": "div", "children": [], "unit": "F", "item": {"name": ""}}),
    ):
        answered = chat(client, response_format=strict_format(schema))
        assert answered.status_code == 200, answered.text
        assert json.loads(answered.json()["choices"][0]["message"]["content"]) == expected


STRICT_REFUSALS = [
    ({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}, "()", "'additionalProperties'"),
    (closed({"a": {"type": "string"}}, additionalProperties=True), "()", "'additionalProperties'"),
    ({**closed({"a": {"type": "string"}, "b": {"type": "string"}}), "required": ["a"]}, "()", "Missing 'b'"),
    (closed({"a": {"type": "array", "uniqueItems": True}}), "('properties', 'a')", "'uniqueItems'"),
    (closed({"a": {"type": "string", "format": "uri"}}), "('properties', 'a')", "'uri' is not a valid format"),
    (closed({"a": {"oneOf": [{"type": "string"}]}}), "('properties', 'a')", "'oneOf'"),
    (closed({"a": {"$ref": "https://example.com/a.json"}}), "('properties', 'a')", "local"),
    (closed({"a": {"type": "object"}}), "('properties', 'a')", "'additionalProperties'"),
    (closed({"a": True}), "('properties', 'a')", "must be a JSON Schema object"),
    ({"anyOf": [closed({"a": {"type": "string"}})]}, None, "got 'type: \"None\"'"),
    ({"type": "array", "items": {"type": "string"}}, None, "got 'type: \"array\"'"),
    (closed({"a": {"type": "date"}}), "('properties', 'a')", "'date' is not supported"),
]


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
@pytest.mark.parametrize("field", ["chat response_format", "responses text.format", "chat tool", "responses tool"])
@pytest.mark.parametrize(("schema", "context", "complaint"), STRICT_REFUSALS)
def test_a_strict_schema_outside_the_supported_subset_is_refused_by_name(client, field, schema, context, complaint):
    send, param, code, name = SCHEMA_FIELDS[field]
    strict = {
        "chat response_format": lambda: chat(client, response_format=strict_format(schema), stream=True),
        "responses text.format": lambda: respond(
            client,
            input="x",
            stream=True,
            text={"format": {"type": "json_schema", "name": "s", "strict": True, "schema": schema}},
        ),
        "chat tool": lambda: chat(
            client,
            tools=[{"type": "function", "function": {"name": "f", "strict": True, "parameters": schema}}],
            tool_choice="required",
        ),
        "responses tool": lambda: respond(
            client, input="x", tools=[{"type": "function", "name": "f", "strict": True, "parameters": schema}]
        ),
    }[field]()
    assert strict.status_code == 400, strict.text
    error = strict.json()["error"]
    assert error["param"] == param and error["code"] == code
    where = "" if context is None else f"In context={context}, "
    assert error["message"].startswith(f"Invalid schema for {name}: {where}")
    assert complaint in error["message"]
    # The same schema without strict is the legacy mode: answered with the smallest fitting value.
    assert send(client, schema).status_code == 200


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
def test_strict_schemas_keep_to_the_documented_size_limits(client):
    def nest(levels):
        schema = closed({"leaf": {"type": "string"}})
        for _ in range(levels - 1):
            schema = closed({"inner": schema})
        return schema

    assert chat(client, response_format=strict_format(nest(10))).status_code == 200
    deep = chat(client, response_format=strict_format(nest(11)))
    assert deep.status_code == 400 and "11 levels of nesting exceeds limit of 10." in deep.json()["error"]["message"]
    # Arrays do not add a level; objects inside them do.
    listed = closed({"rows": {"type": "array", "items": nest(9)}})
    assert chat(client, response_format=strict_format(listed)).status_code == 200

    wide = closed({f"p{n}": {"type": "string"} for n in range(5000)})
    assert chat(client, response_format=strict_format(wide)).status_code == 200
    over = closed(
        {f"p{n}": {"type": "string"} for n in range(4999)},
        **{"$defs": {"d": closed({"x": {"type": "string"}, "y": {"type": "string"}})}},
    )
    refused = chat(client, response_format=strict_format(over))
    assert refused.status_code == 400 and "more than 5000 object properties" in refused.json()["error"]["message"]


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
@pytest.mark.parametrize(
    "wrap",
    [
        lambda inner: {"type": "object", "properties": {"a": inner}},
        lambda inner: {"type": "array", "items": inner},
        lambda inner: {"anyOf": [inner]},
    ],
    ids=["properties", "items", "anyOf"],
)
def test_a_project_refuses_a_strict_format_nested_too_deeply_to_close(client, wrap):
    schema = {"type": "string"}
    for _ in range(1500):
        schema = wrap(schema)
    schema = {"type": "object", "properties": {"top": schema}}
    text = {"format": {"type": "json_schema", "name": "s", "strict": True, "schema": schema}}
    body = {"model": "gpt-demo", "input": "x", "text": text}
    for base in (V1, PROJECT_V1):
        refused = client.post(f"{base}/responses", headers=API_HEADERS, json=body)
        assert refused.status_code == 400, base
        assert refused.json()["error"]["code"] == "invalid_json_schema"
    assert "the schema is nested more than 64 levels deep." in refused.json()["error"]["message"]


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
def test_strict_must_be_a_boolean(client):
    schema = closed({"a": {"type": "string"}})
    for refused in (
        chat(
            client,
            response_format={"type": "json_schema", "json_schema": {"name": "s", "strict": "yes", "schema": schema}},
        ),
        respond(
            client, input="x", text={"format": {"type": "json_schema", "name": "s", "strict": 1, "schema": schema}}
        ),
        chat(client, tools=[{"type": "function", "function": {"name": "f", "strict": "yes", "parameters": schema}}]),
        respond(client, input="x", tools=[{"type": "function", "name": "f", "strict": "no", "parameters": schema}]),
    ):
        assert refused.status_code == 400, refused.text
        error = refused.json()["error"]
        assert error["message"].startswith(f"Invalid type for '{error['param']}': expected a boolean, but got a")
        assert error["code"] == "invalid_type"
        assert error["param"].endswith(".strict")
    # The SDKs send null for an unset strict; it is the legacy mode.
    loose = {"type": "object"}
    assert (
        chat(
            client, tools=[{"type": "function", "function": {"name": "f", "strict": None, "parameters": loose}}]
        ).status_code
        == 200
    )
    assert (
        respond(
            client, input="x", text={"format": {"type": "json_schema", "name": "s", "strict": None, "schema": loose}}
        ).status_code
        == 200
    )


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
def test_a_strict_format_is_never_served_from_the_semantic_cache(client):
    schema = closed({"z": {"type": "string"}, "a": {"type": "integer"}})
    reordered = closed({"a": {"type": "integer"}, "z": {"type": "string"}})
    first = chat(client, "Strict cache probe", response_format=strict_format(schema))
    second = chat(client, "Strict cache probe", response_format=strict_format(reordered))
    assert "x-semantic-cache" not in first.headers and "x-semantic-cache" not in second.headers
    assert first.json()["choices"][0]["message"]["content"] == '{"z":"","a":0}'
    assert second.json()["choices"][0]["message"]["content"] == '{"a":0,"z":""}'
    # A legacy format still takes part, as before.
    legacy = {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}}
    assert chat(client, "Legacy cache probe", response_format=legacy).headers["x-semantic-cache"] == "miss"
    assert chat(client, "Legacy cache probe", response_format=legacy).headers["x-semantic-cache"] == "hit"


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


@pytest.mark.contract("V1-RESPONSES-CHAINING")
def test_a_chain_continues_the_same_after_its_earlier_responses_are_deleted(client):
    first = respond(client, input="My name is Ada.", instructions="Be brief.").json()
    second = respond(client, input="What is my name?", previous_response_id=first["id"]).json()
    kept = respond(client, input="And again?", previous_response_id=second["id"]).json()
    assert client.delete(f"{V1}/responses/{first['id']}", headers=API_HEADERS).status_code == 200
    again = respond(client, input="And again?", previous_response_id=second["id"]).json()
    assert again["usage"] == kept["usage"] and again["output_text"] == kept["output_text"]
    assert respond(client, input="x", previous_response_id=first["id"]).status_code == 400


@pytest.mark.contract("V1-RESPONSES-CHAINING")
def test_branches_from_one_response_never_see_each_other(client):
    def branch(turn):
        root = respond(client, input="Start here.").json()
        taken = respond(client, input=turn, previous_response_id=root["id"]).json()
        return respond(client, input="Next?", previous_response_id=taken["id"]).json()

    root = respond(client, input="Start here.").json()
    long = respond(client, input="x" * 400, previous_response_id=root["id"]).json()
    short = respond(client, input="y", previous_response_id=root["id"]).json()
    after_short = respond(client, input="Next?", previous_response_id=short["id"]).json()
    after_long = respond(client, input="Next?", previous_response_id=long["id"]).json()
    # Each continuation reads exactly what a chain without the other branch would.
    assert after_short["usage"] == branch("y")["usage"]
    assert after_long["usage"] == branch("x" * 400)["usage"]
    assert after_long["usage"]["input_tokens"] >= after_short["usage"]["input_tokens"] + 100


@pytest.mark.contract("V1-CONVERSATIONS")
def test_a_conversation_edit_leaves_responses_made_before_it_unchanged(client):
    conversation_id = client.post(
        f"{PROJECT_V1}/conversations", headers=API_HEADERS, json={"items": [{"role": "user", "content": "z" * 400}]}
    ).json()["id"]
    made = respond(client, input="Hello.", conversation=conversation_id).json()
    before = respond(client, input="Next?", previous_response_id=made["id"], store=False).json()
    via_conversation = respond(client, input="Next?", conversation=conversation_id, store=False).json()
    assert via_conversation["usage"] == before["usage"]

    items = client.get(f"{PROJECT_V1}/conversations/{conversation_id}/items?order=asc", headers=API_HEADERS).json()[
        "data"
    ]
    client.delete(f"{PROJECT_V1}/conversations/{conversation_id}/items/{items[0]['id']}", headers=API_HEADERS)
    after = respond(client, input="Next?", previous_response_id=made["id"], store=False).json()
    assert after["usage"] == before["usage"]
    # The conversation itself now reads without the deleted item (and with the turn added through it above).
    edited = respond(client, input="Next?", conversation=conversation_id, store=False).json()
    assert edited["usage"]["input_tokens"] <= before["usage"]["input_tokens"] - 50


@pytest.mark.contract("V1-CONVERSATIONS")
def test_concurrent_responses_on_one_conversation_each_keep_their_own_turn(tmp_path, monkeypatch):
    monkeypatch.delenv("FOUNDRY_LATENCY_MS", raising=False)
    document = base_config()
    document["deployments"][0]["latency_ms"] = 50
    config_path = tmp_path / "foundry.json"
    config_path.write_text(json.dumps(document), encoding="utf-8")
    app = create_app(config_path)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:

            async def post(**body):
                sent = await http.post(f"{V1}/responses", headers=API_HEADERS, json={"model": "gpt-demo", **body})
                return sent.json()

            conversation_id = (await http.post(f"{PROJECT_V1}/conversations", headers=API_HEADERS, json={})).json()[
                "id"
            ]
            # Both read the empty conversation before either appends.
            left, right = await asyncio.gather(
                post(input="x" * 400, conversation=conversation_id), post(input="y", conversation=conversation_id)
            )
            listed = await http.get(
                f"{PROJECT_V1}/conversations/{conversation_id}/items?order=asc", headers=API_HEADERS
            )
            follow = await post(input="Next?", previous_response_id=right["id"], store=False)
            alone = await post(input="y")
            alone_follow = await post(input="Next?", previous_response_id=alone["id"], store=False)
            return left, right, listed.json()["data"], follow, alone_follow

    left, right, listed, follow, alone_follow = asyncio.run(scenario())
    assert left["usage"]["input_tokens"] >= right["usage"]["input_tokens"] + 90
    assert len(listed) == 4 and {item["id"] for item in listed} >= {left["output"][0]["id"], right["output"][0]["id"]}
    # The right-hand response continued from the empty conversation, not from the left-hand turn.
    assert follow["usage"] == alone_follow["usage"]


@pytest.mark.contract("V1-RESPONSES-CHAINING")
@pytest.mark.parametrize("deployment", ["gpt-nofilter", "gpt-demo"])
def test_every_prompt_count_matches_flattening_and_stripping_the_prompt(client, monkeypatch, deployment):
    """The count carried by each stored context equals the original count of the flattened text, turn by turn.

    gpt-nofilter takes the carried count; gpt-demo's filter reads the text, so it is flattened as before.
    """
    from app import engine, responses

    real_generate, seen = responses.generate, []

    async def checked(state, served, messages, wire, **options):
        oracle = engine.estimate_tokens(engine.prompt_text_from_messages(messages))
        assert options["prompt_tokens"] == wire.prompt_tokens == oracle
        generation = await real_generate(state, served, messages, wire, **options)
        if generation.payload is not None:
            assert generation.payload["usage"]["input_tokens"] == oracle
        seen.append(oracle)
        return generation

    monkeypatch.setattr(responses, "generate", checked)

    def say(**body):
        sent = client.post(f"{V1}/responses", headers=API_HEADERS, json={"model": deployment, **body})
        assert sent.status_code == 200, sent.text
        return sent.json()

    conversation_id = client.post(
        f"{PROJECT_V1}/conversations",
        headers=API_HEADERS,
        json={"items": [{"role": "user", "content": "  Grüße aus Köln  "}, {"role": "assistant", "content": ""}]},
    ).json()["id"]
    first = say(input="日本語で答えて。\u3000", conversation=conversation_id, instructions="  Be brief.\n")
    say(input=" \t\u2028", conversation=conversation_id)
    say(input="", conversation=conversation_id, instructions="")
    called = say(input="Weather?", tools=RESPONSE_TOOLS, tool_choice="required", conversation=conversation_id)
    call = called["output"][-1]
    say(
        input=[{"type": "function_call_output", "call_id": call["call_id"], "output": "سماء صافية \u00a0"}],
        conversation=conversation_id,
    )
    items = client.get(f"{PROJECT_V1}/conversations/{conversation_id}/items?order=asc", headers=API_HEADERS).json()[
        "data"
    ]
    client.delete(f"{PROJECT_V1}/conversations/{conversation_id}/items/{items[0]['id']}", headers=API_HEADERS)
    say(input="Après la suppression 🎉", conversation=conversation_id)
    # Branches from a response made before the delete, one of them with multipart input.
    left = say(input="left ", previous_response_id=first["id"])
    multipart = [{"type": "input_text", "text": "мир "}, {"type": "input_text", "text": "\u3000"}]
    right = say(input=[{"role": "user", "content": multipart}], previous_response_id=first["id"])
    say(input="next", previous_response_id=left["id"], instructions="\u3000")
    say(
        input=[{"role": "developer", "content": "dev"}, {"role": "user", "content": " "}],
        previous_response_id=right["id"],
    )
    assert len(seen) == 10 and len(set(seen)) > 5


@pytest.mark.contract("V1-CONVERSATIONS")
def test_conversation_lifecycle_and_items(client):
    def call(method, path, **kwargs):
        return client.request(method, f"{PROJECT_V1}/conversations{path}", headers=API_HEADERS, **kwargs)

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

    for bad, status in (("?order=sideways", 400), ("?limit=101", 400), ("?after=msg_absent", 404)):
        assert call("GET", f"/{conversation_id}/items{bad}").status_code == status, bad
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
        assert gone.status_code == 404 and gone.json()["error"]["code"] == "not_found"


@pytest.mark.contract("V1-CONVERSATIONS")
def test_an_account_serves_no_conversations(client):
    """Only a project does: live answered an account's as a path it does not have."""
    made = client.post(f"{PROJECT_V1}/conversations", headers=API_HEADERS, json={}).json()["id"]
    item = f"/{made}/items/msg_x"
    for method, path in [(m, p) for p in ("", f"/{made}", f"/{made}/items", item) for m in ("GET", "POST", "DELETE")]:
        refused = client.request(method, f"{V1}/conversations{path}", headers=API_HEADERS, json={})
        assert (refused.status_code, refused.json()) == (
            404,
            {"error": {"code": "404", "message": "Resource not found"}},
        ), (method, path)
    assert client.get(f"{PROJECT_V1}/conversations/{made}", headers=API_HEADERS).status_code == 200
    assert client.post(f"{V1}/conversations", json={}).status_code == 401


@pytest.mark.contract("V1-CONVERSATIONS")
def test_responses_read_and_extend_a_conversation(client):
    conversation_id = client.post(f"{PROJECT_V1}/conversations", headers=API_HEADERS, json={}).json()["id"]
    first = respond(client, input="My name is Ada.", conversation=conversation_id).json()
    assert first["conversation"] == {"id": conversation_id}
    second = respond(client, input="What is my name?", conversation={"id": conversation_id}).json()
    assert second["usage"]["input_tokens"] > respond(client, input="What is my name?").json()["usage"]["input_tokens"]

    items = client.get(f"{PROJECT_V1}/conversations/{conversation_id}/items?order=asc", headers=API_HEADERS).json()[
        "data"
    ]
    assert [(item["type"], item["role"]) for item in items] == [("message", "user"), ("message", "assistant")] * 2
    assert items[1]["id"] == first["output"][0]["id"]

    missing = respond(client, input="x", conversation="conv_absent")
    assert missing.status_code == 404 and missing.json()["error"]["message"].endswith("not found.")
    # A blocked prompt adds nothing.
    assert respond(client, input="[simulate:violence=6]", conversation=conversation_id).status_code == 400
    assert (
        len(client.get(f"{PROJECT_V1}/conversations/{conversation_id}/items", headers=API_HEADERS).json()["data"]) == 4
    )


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
    assert client.post(path.split("?")[0], headers=API_HEADERS, json={"text": "x"}).status_code == 404
    assert client.post(path, json={"text": "x"}).status_code == 401

    document = base_config()
    document["content_safety"] = {"simulation_triggers": False}
    quiet = make_client(document)
    off = quiet.post(path, headers=API_HEADERS, json={"text": "[simulate:protected-material]"})
    assert off.json() == {"protectedMaterialAnalysis": {"detected": False}}


def test_a_call_cut_by_the_token_limit_reports_no_more_tokens_than_the_limit(client):
    # The tool's name was counted whole however little room there was: 9 tokens against a limit of 1.
    named = [{"type": "function", "function": {"name": "a_function_with_quite_a_long_name"}}]
    cut = chat(client, tools=named, tool_choice="required", max_tokens=1).json()
    assert cut["choices"][0]["finish_reason"] == "length"
    assert cut["usage"]["completion_tokens"] == 1
    whole = chat(client, tools=named, tool_choice="required", max_tokens=100).json()
    assert (whole["choices"][0]["finish_reason"], whole["usage"]["completion_tokens"]) == ("tool_calls", 9)

    long_name = "f" * 80
    tool = {"type": "function", "name": long_name, "parameters": {"type": "object", "properties": {}}}
    reply = respond(client, input="x", tools=[tool], tool_choice="required", max_output_tokens=16).json()
    assert (reply["status"], reply["usage"]["output_tokens"]) == ("incomplete", 16)


@pytest.mark.contract("V1-CONVERSATIONS")
def test_a_conversation_update_without_metadata_is_refused_and_keeps_what_it_had(client):
    made = client.post(f"{PROJECT_V1}/conversations", headers=API_HEADERS, json={"metadata": {"team": "a"}}).json()
    path = f"{PROJECT_V1}/conversations/{made['id']}"
    refused = client.post(path, headers=API_HEADERS, json={})
    assert (refused.status_code, refused.json()["error"]["param"]) == (400, "metadata")
    assert client.get(path, headers=API_HEADERS).json()["metadata"] == {"team": "a"}
    # The contract lets it be null, which clears it.
    assert client.post(path, headers=API_HEADERS, json={"metadata": None}).json()["metadata"] == {}


@pytest.mark.contract("V1-CONVERSATIONS")
def test_a_conversations_safety_identifier_must_be_a_string(client):
    def create(value):
        return client.post(f"{PROJECT_V1}/conversations", headers=API_HEADERS, json={"safety_identifier": value})

    for value in (7, ["user-1"], {"id": "user-1"}):
        assert (create(value).status_code, create(value).json()["error"]["param"]) == (400, "safety_identifier"), value
    assert create("user-1").status_code == create(None).status_code == 200
