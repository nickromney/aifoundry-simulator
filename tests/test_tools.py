"""app.tools decided without HTTP: one case per rule in its docstring.

tests/test_tools_and_state.py shows the wire shapes these produce. This file
pins the decisions themselves, and `make mutation-gate` holds app.tools to
zero surviving mutants against it.
"""

from __future__ import annotations

import json

import pytest

from app.tools import (
    SERVICE_TIERS,
    FunctionTool,
    SchemaProblem,
    ToolCall,
    check_schema,
    decide_tool_call,
    schema_instance,
    served_tier,
    structured_text,
)

WEATHER = FunctionTool(
    "get_weather",
    {"type": "object", "properties": {"city": {"type": "string"}, "days": {"type": "integer"}}, "required": ["city"]},
)
CLOCK = FunctionTool("get_time")


def user(content):
    return [{"role": "user", "content": content}]


def decide(messages, mode="auto", forced=None, tools=(WEATHER, CLOCK), triggers=True):
    return decide_tool_call(list(tools), mode, forced, messages, triggers=triggers)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        # Not a schema at all.
        (None, None),
        ("string", None),
        ({}, None),
        ({"type": "null"}, None),
        # Scalars.
        ({"type": "string"}, ""),
        ({"type": "boolean"}, False),
        ({"type": "integer"}, 0),
        ({"type": "number"}, 0),
        ({"type": "integer", "minimum": 3}, 3),
        ({"type": "number", "minimum": 1.5}, 1.5),
        ({"type": "integer", "minimum": True}, 0),
        ({"type": "integer", "minimum": "3"}, 0),
        # const wins over enum, enum over type; an empty or malformed enum is ignored.
        ({"const": "x", "enum": ["a"], "type": "integer"}, "x"),
        ({"const": None, "type": "string"}, None),
        ({"enum": ["a", "b"], "type": "integer"}, "a"),
        ({"enum": [], "type": "string"}, ""),
        ({"enum": "ab", "type": "string"}, ""),
        # The first branch of a combinator, in anyOf, oneOf, allOf order.
        ({"anyOf": [{"type": "string"}, {"type": "integer"}]}, ""),
        ({"oneOf": [{"type": "integer"}, {"type": "string"}]}, 0),
        ({"allOf": [{"type": "boolean"}]}, False),
        ({"oneOf": [{"type": "integer"}], "anyOf": [{"type": "string"}]}, ""),
        ({"allOf": [{"type": "integer"}], "oneOf": [{"type": "string"}]}, ""),
        ({"anyOf": [], "type": "boolean"}, False),
        ({"anyOf": {"type": "integer"}, "type": "boolean"}, False),
        # A type list takes its first entry.
        ({"type": ["string", "null"]}, ""),
        ({"type": []}, None),
        # Objects: required properties only, in the order `properties` gives.
        ({"type": "object"}, {}),
        ({"type": "object", "properties": "nope"}, {}),
        ({"properties": {"a": {"type": "string"}}}, {"a": ""}),
        (
            {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}}, "required": ["b"]},
            {"b": 0},
        ),
        (
            {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}}},
            {"a": "", "b": 0},
        ),
        ({"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a", "ghost"]}, {"a": ""}),
        ({"type": "object", "properties": {"a": {"type": "string"}}, "required": "a"}, {"a": ""}),
        ({"type": "object", "properties": {"a": {"type": "string"}}, "required": []}, {}),
        # A malformed member of `required` is not a property name; nothing raises.
        ({"type": "object", "properties": {"a": {"type": "string"}}, "required": [{}, "a"]}, {"a": ""}),
        # Arrays: empty unless minItems asks for 1 to 8 items.
        ({"type": "array", "items": {"type": "string"}}, []),
        ({"type": "array", "items": {"type": "integer"}, "minItems": 1}, [0]),
        ({"type": "array", "items": {"type": "integer"}, "minItems": 8}, [0] * 8),
        ({"type": "array", "items": {"type": "integer"}, "minItems": 9}, []),
        ({"type": "array", "items": {"type": "integer"}, "minItems": 0}, []),
        ({"type": "array", "items": {"type": "integer"}, "minItems": True}, []),
        ({"type": "array", "items": {"type": "integer"}, "minItems": "2"}, []),
        ({"type": "array", "minItems": 2}, [None, None]),
    ],
)
def test_schema_instance_is_the_smallest_value_that_fits(schema, expected):
    found = schema_instance(schema)
    assert found == expected
    assert type(found) is type(expected)


def test_schema_instance_follows_local_refs_from_the_root():
    root = {
        "type": "object",
        "properties": {"pet": {"$ref": "#/$defs/pet"}, "tag": {"$ref": "#/definitions/tags/label"}},
        "$defs": {"pet": {"type": "object", "properties": {"legs": {"type": "integer", "minimum": 4}}}},
        "definitions": {"tags": {"label": {"enum": ["small"]}}},
    }
    assert schema_instance(root) == {"pet": {"legs": 4}, "tag": "small"}


@pytest.mark.parametrize(
    "ref",
    [
        "#/$defs/missing",  # nothing there
        "#/$defs/text/deeper",  # walks through a non-object
        "#/$defs/text",  # resolves to a non-object
    ],
)
def test_a_ref_that_resolves_to_no_schema_yields_null(ref):
    root = {"type": "object", "properties": {"a": {"$ref": ref, "type": "string"}}, "$defs": {"text": "not a schema"}}
    assert schema_instance(root) == {"a": None}


@pytest.mark.parametrize("ref", ["https://example.com/schema.json", "$defs/pet", 7])
def test_a_ref_that_is_not_local_is_ignored(ref):
    assert schema_instance({"$ref": ref, "type": "string"}) == ""


def test_schema_instance_stops_recursing_at_depth_eight():
    def nested(levels):
        schema = {"type": "string"}
        for _ in range(levels):
            schema = {"type": "array", "minItems": 1, "items": schema}
        return schema

    def unwrap(value, levels):
        for _ in range(levels):
            assert isinstance(value, list) and len(value) == 1
            value = value[0]
        return value

    # The string at depth 8 is still built; one level further is cut to null.
    assert unwrap(schema_instance(nested(8)), 8) == ""
    assert unwrap(schema_instance(nested(9)), 9) is None
    # A schema that refers to itself ends instead of recursing forever.
    assert schema_instance({"type": "object", "properties": {"me": {"$ref": "#"}}}) is not None
    looped = {"type": "object", "properties": {"me": {"$ref": "#/properties/me"}}}
    assert schema_instance(looped) == {"me": None}


WRAPPERS = {
    "array": lambda inner: {"type": "array", "minItems": 1, "items": inner},
    "object": lambda inner: {"type": "object", "properties": {"k": inner}},
    "anyOf": lambda inner: {"anyOf": [inner]},
}
UNWRAP = {"array": lambda value: value[0], "object": lambda value: value["k"], "anyOf": lambda value: value}


@pytest.mark.parametrize("kind", sorted(WRAPPERS))
def test_every_nesting_keyword_counts_one_level_of_depth(kind):
    def build(levels):
        schema = {"type": "string"}
        for _ in range(levels):
            schema = WRAPPERS[kind](schema)
        return schema

    def leaf(levels):
        value = schema_instance(build(levels))
        for _ in range(levels):
            value = UNWRAP[kind](value)
        return value

    assert leaf(8) == ""
    assert leaf(9) is None


@pytest.mark.parametrize("kind", sorted(WRAPPERS))
def test_a_ref_resolves_against_the_root_from_inside_every_nesting_keyword(kind):
    root = {**WRAPPERS[kind]({"$ref": "#/$defs/size"}), "$defs": {"size": {"enum": ["small"]}}}
    assert UNWRAP[kind](schema_instance(root)) == "small"


def test_structured_text():
    assert structured_text(None, model="m", prompt="p") is None
    assert structured_text({"type": "text"}, model="m", prompt="p") is None
    assert (
        structured_text({"type": "json_object"}, model="m", prompt="p") == '{"simulated":true,"model":"m","prompt":"p"}'
    )
    schema = {"type": "object", "properties": {"a": {"type": "array", "minItems": 2, "items": {"type": "integer"}}}}
    assert structured_text({"type": "json_schema", "schema": schema}, model="m", prompt="p") == '{"a":[0,0]}'
    # No schema, or an empty one, is JSON null rather than an error.
    assert structured_text({"type": "json_schema"}, model="m", prompt="p") == "null"
    assert structured_text({"type": "json_schema", "schema": None}, model="m", prompt="p") == "null"


def test_schema_instance_keeps_the_order_of_properties_not_of_required():
    schema = {
        "type": "object",
        "properties": {"z": {"type": "string"}, "m": {"type": "boolean"}, "a": {"type": "integer"}},
        "required": ["a", "z", "m"],
    }
    assert list(schema_instance(schema)) == ["z", "m", "a"]
    assert structured_text({"type": "json_schema", "schema": schema}, model="m", prompt="p") == (
        '{"z":"","m":false,"a":0}'
    )


def closed(properties, **extra):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
        **extra,
    }


def problem(schema, *, strict=False):
    with pytest.raises(SchemaProblem) as raised:
        check_schema(schema, strict=strict)
    return str(raised.value)


def nest_items(levels):
    schema = {"type": "string"}
    for _ in range(levels):
        schema = {"type": "array", "items": schema}
    return schema


def nest_objects(levels):
    schema = closed({"leaf": {"type": "string"}})
    for _ in range(levels - 1):
        schema = closed({"inner": schema})
    return schema


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        ({"type": 7}, "In context=(), 'type' must be a string or an array of strings."),
        ({"type": ["string", 3]}, "In context=(), 'type' must be a string or an array of strings."),
        ({"required": "a"}, "In context=(), 'required' must be an array of strings."),
        ({"required": ["a", {}]}, "In context=(), 'required' must be an array of strings."),
        ({"properties": ["a"]}, "In context=(), 'properties' must be an object of schemas."),
        ({"properties": {"a": 1}}, "In context=('properties', 'a'), a schema must be a JSON Schema object."),
        ({"$defs": []}, "In context=(), '$defs' must be an object of schemas."),
        ({"definitions": {"d": "x"}}, "In context=('definitions', 'd'), a schema must be a JSON Schema object."),
        ({"anyOf": {"type": "string"}}, "In context=(), 'anyOf' must be an array of schemas."),
        ({"oneOf": "x"}, "In context=(), 'oneOf' must be an array of schemas."),
        ({"allOf": [3]}, "In context=('allOf', 0), a schema must be a JSON Schema object."),
        ({"anyOf": [{"type": "string"}, 2]}, "In context=('anyOf', 1), a schema must be a JSON Schema object."),
        ({"items": "x"}, "In context=('items',), a schema must be a JSON Schema object."),
        ({"items": [{}, {"type": 3}]}, "In context=('items', 1), 'type' must be a string or an array of strings."),
        (
            {"additionalProperties": {"required": 1}},
            "In context=('additionalProperties',), 'required' must be an array of strings.",
        ),
        ({"not": {"type": 3}}, "In context=('not',), 'type' must be a string or an array of strings."),
        ({"$ref": 7}, "In context=(), '$ref' must be a string."),
        ({"$ref": "#/$defs/none"}, "In context=(), '$ref' '#/$defs/none' does not resolve to a schema."),
        (
            {"$ref": "#/$defs/t/x", "$defs": {"t": {}}},
            "In context=(), '$ref' '#/$defs/t/x' does not resolve to a schema.",
        ),
        (
            {"$ref": "#/$defs/s", "$defs": {"s": "text"}},
            "In context=(), '$ref' '#/$defs/s' does not resolve to a schema.",
        ),
        ({"$ref": "#/anyOf/1", "anyOf": [{}]}, "In context=(), '$ref' '#/anyOf/1' does not resolve to a schema."),
        ({"$ref": "#/anyOf/x", "anyOf": [{}]}, "In context=(), '$ref' '#/anyOf/x' does not resolve to a schema."),
        (
            # ~01 is the key "~1", not a slash: ~1 is decoded before ~0.
            {"$ref": "#/$defs/~01", "$defs": {"/": {}}},
            "In context=(), '$ref' '#/$defs/~01' does not resolve to a schema.",
        ),
        (
            {"$ref": "#/$defs/a", "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}}},
            "In context=(), '$ref' '#/$defs/a' is circular: it never reaches a schema.",
        ),
        ({"$ref": "#"}, "In context=(), '$ref' '#' is circular: it never reaches a schema."),
        (
            {
                "$ref": "#/$defs/a",
                "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/c"}, "c": {"$ref": "#/$defs/b"}},
            },
            "In context=(), '$ref' '#/$defs/a' is circular: it never reaches a schema.",
        ),
        (
            {"properties": {"a": {"$ref": "#/$defs/x"}}, "$defs": {"x": {"$ref": "#/$defs/x"}}},
            "In context=('properties', 'a'), '$ref' '#/$defs/x' is circular: it never reaches a schema.",
        ),
        (nest_items(65), "In context=" + repr(("items",) * 65) + ", the schema is nested more than 64 levels deep."),
    ],
)
def test_check_schema_names_a_malformed_member(schema, message):
    assert problem(schema) == message


@pytest.mark.parametrize(
    "schema",
    [
        {},
        {"type": "object", "properties": {"a": {"type": "string", "minLength": 2}}, "required": ["a"]},
        {"type": ["string", "null"], "enum": "loose", "minimum": "x"},
        {"type": "array", "items": True, "minItems": 9},
        {"items": [{"type": "string"}, False]},
        {"additionalProperties": True, "not": {"type": "null"}, "properties": {"t": True}},
        {"additionalProperties": {"type": "string"}},
        {"properties": {"me": {"$ref": "#"}, "far": {"$ref": "https://example.com/s.json"}, "rel": {"$ref": "x"}}},
        {
            "properties": {"pet": {"$ref": "#/$defs/pet"}},
            "$defs": {"pet": {"$ref": "#/definitions/dog"}},
            "definitions": {"dog": {}},
        },
        {"properties": {"t": {"$ref": "#/$defs/t"}}, "$defs": {"t": True}},
        {
            "properties": {"a/b": {"$ref": "#/$defs/a~1b"}, "t~x": {"$ref": "#/$defs/t~0x"}},
            "$defs": {"a/b": {}, "t~x": {}},
        },
        {"properties": {"x": {"$ref": "#/$defs/~01"}}, "$defs": {"~1": {}}},
        {"anyOf": [{"type": "string"}], "properties": {"a": {"$ref": "#/anyOf/0"}}},
        {"properties": {"a": {"$ref": "#/$defs/b"}}, "$defs": {"b": {"$ref": "https://example.com/b.json"}}},
        {"properties": {"a": {"$ref": "#/$defs/b"}}, "$defs": {"b": {"$ref": "#/$defs/c"}, "c": {"type": "string"}}},
        nest_items(64),
    ],
)
def test_check_schema_takes_a_loose_schema_when_not_strict(schema):
    check_schema(schema, strict=False)


STRICT_KEYWORDS = [
    "minLength",
    "maxLength",
    "pattern",
    "format",
    "minimum",
    "maximum",
    "multipleOf",
    "patternProperties",
    "unevaluatedProperties",
    "propertyNames",
    "minProperties",
    "maxProperties",
    "unevaluatedItems",
    "contains",
    "minContains",
    "maxContains",
    "minItems",
    "maxItems",
    "uniqueItems",
    "allOf",
    "oneOf",
    "not",
    "if",
    "then",
    "else",
    "dependentRequired",
    "dependentSchemas",
]


@pytest.mark.parametrize("keyword", STRICT_KEYWORDS)
def test_a_strict_schema_refuses_each_unsupported_keyword(keyword):
    # Each value is well formed, so legacy mode takes what strict refuses.
    value = [{}] if keyword in ("allOf", "oneOf") else {} if keyword == "not" else 1
    schema = closed({"a": {"type": "string", keyword: value}})
    assert (
        problem(schema, strict=True)
        == f"In context=('properties', 'a'), '{keyword}' is not permitted in a strict schema."
    )
    check_schema(schema, strict=False)


@pytest.mark.parametrize("kind", ["string", "number", "boolean", "integer", "array", "null"])
def test_a_strict_schema_takes_each_supported_type(kind):
    check_schema(closed({"a": {"type": kind}, "b": {"type": [kind, "null"]}}), strict=True)


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        ({"type": "array"}, "In context=(), the root schema must be an object ('type': 'object'), not anyOf."),
        ({"type": ["object"]}, "In context=(), the root schema must be an object ('type': 'object'), not anyOf."),
        (
            {"properties": {}, "additionalProperties": False},
            "In context=(), the root schema must be an object ('type': 'object'), not anyOf.",
        ),
        (
            closed({}, anyOf=[closed({})]),
            "In context=(), the root schema must be an object ('type': 'object'), not anyOf.",
        ),
        ({"type": "object"}, "In context=(), 'additionalProperties' is required to be supplied and to be false."),
        (
            closed({}, additionalProperties=True),
            "In context=(), 'additionalProperties' is required to be supplied and to be false.",
        ),
        (
            closed({}, additionalProperties={"type": "string"}),
            "In context=(), 'additionalProperties' is required to be supplied and to be false.",
        ),
        (
            {**closed({"a": {"type": "string"}, "b": {"type": "string"}}), "required": ["a"]},
            "In context=(), 'required' is required to be supplied and to be an array including every key in properties. Missing 'b'.",
        ),
        (
            {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False},
            "In context=(), 'required' is required to be supplied and to be an array including every key in properties. Missing 'a'.",
        ),
        (
            closed({"a": {"properties": {"x": {"type": "string"}}, "required": ["x"]}}),
            "In context=('properties', 'a'), 'additionalProperties' is required to be supplied and to be false.",
        ),
        (
            closed({"a": {"type": "date"}}),
            "In context=('properties', 'a'), type 'date' is not supported in a strict schema.",
        ),
        (
            closed({"a": {"type": ["string", "date"]}}),
            "In context=('properties', 'a'), type 'date' is not supported in a strict schema.",
        ),
        (closed({"a": True}), "In context=('properties', 'a'), a schema must be a JSON Schema object."),
        (
            closed({"a": {"type": "array", "items": [{"type": "string"}]}}),
            "In context=('properties', 'a', 'items'), a schema must be a JSON Schema object.",
        ),
        (
            closed({"a": {"$ref": "#/$defs/t"}}, **{"$defs": {"t": True}}),
            "In context=('properties', 'a'), '$ref' '#/$defs/t' does not resolve to a schema.",
        ),
        (closed({}, **{"$defs": {"t": True}}), "In context=('$defs', 't'), a schema must be a JSON Schema object."),
        (
            closed({"a": {"$ref": "#/$defs/t"}}, **{"$defs": {"t": {"$ref": "#/$defs/u"}}}),
            "In context=('properties', 'a'), '$ref' '#/$defs/t' does not resolve to a schema.",
        ),
        (
            closed({"a": {"$ref": "https://example.com/a.json"}}),
            "In context=('properties', 'a'), '$ref' 'https://example.com/a.json' is not supported; only local references ('#...') are.",
        ),
        (
            nest_objects(6),
            "In context=" + repr(("properties", "inner") * 5) + ", objects are nested more than 5 levels deep.",
        ),
        (
            closed({"rows": {"type": "array", "items": nest_objects(5)}}),
            "In context="
            + repr(("properties", "rows", "items") + ("properties", "inner") * 4)
            + ", objects are nested more than 5 levels deep.",
        ),
        (
            closed({"either": {"anyOf": [nest_objects(5), {"type": "null"}]}}),
            "In context="
            + repr(("properties", "either", "anyOf", 0) + ("properties", "inner") * 4)
            + ", objects are nested more than 5 levels deep.",
        ),
        (
            closed(
                {f"p{n}": {"type": "string"} for n in range(100)}, **{"$defs": {"d": closed({"x": {"type": "string"}})}}
            ),
            "In context=('$defs', 'd'), the schema has more than 100 object properties.",
        ),
    ],
)
def test_a_strict_schema_outside_the_subset_is_refused(schema, message):
    assert problem(schema, strict=True) == message


@pytest.mark.parametrize(
    "schema",
    [
        closed({}),
        {"type": "object", "additionalProperties": False},
        nest_objects(5),
        closed({"rows": {"type": "array", "items": nest_objects(4)}}),
        closed({"either": {"anyOf": [nest_objects(4), {"type": "null"}]}}),
        # A definition is its own schema: its objects count from the top again.
        closed({"d": {"$ref": "#/$defs/deep"}}, **{"$defs": {"deep": nest_objects(5)}}),
        closed({"d": {"$ref": "#/definitions/deep"}}, definitions={"deep": nest_objects(5)}),
        closed({f"p{n}": {"type": "string"} for n in range(99)}, **{"$defs": {"d": closed({"x": {"type": "string"}})}}),
        closed(
            {"next": {"anyOf": [{"$ref": "#"}, {"type": "null"}]}, "items": {"type": "array", "items": {"$ref": "#"}}}
        ),
        closed({"unit": {"type": ["string", "null"], "enum": ["F", "C"]}, "kind": {"const": "x"}}),
        closed({"a": {"properties": {"x": {"type": "string"}}, "required": ["x"], "additionalProperties": False}}),
    ],
)
def test_a_strict_schema_inside_the_subset_is_taken(schema):
    check_schema(schema, strict=True)


def test_served_tier_resolves_only_auto():
    assert SERVICE_TIERS == ("auto", "default", "flex", "priority")
    assert [served_tier(tier) for tier in SERVICE_TIERS] == ["default", "default", "flex", "priority"]


def test_tool_call_wire_form():
    call = ToolCall(call_id="call_1", name="get_time", arguments="{}")
    assert call.chat_message_call() == {
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_time", "arguments": "{}"},
    }


def test_no_call_without_tools_or_with_choice_none():
    trigger = user("[simulate:tool_call=get_weather]")
    assert decide(trigger, tools=()) is None
    assert decide(trigger, mode="required", tools=()) is None
    assert decide(trigger, mode="none") is None
    assert decide(user("What is the weather?")) is None


def test_required_calls_the_first_tool_and_a_named_choice_calls_that_tool():
    first = decide(user("hello"), mode="required")
    assert (first.name, first.arguments) == ("get_weather", '{"city":""}')
    named = decide(user("hello"), mode="function", forced="get_time")
    assert (named.name, named.arguments) == ("get_time", "{}")
    # Neither reads the trigger: the choice already decided.
    assert decide(user("[simulate:tool_call=get_time]"), mode="required").name == "get_weather"
    assert decide(user("[simulate:tool_call=get_weather]"), mode="function", forced="get_time").name == "get_time"
    assert decide(user('[simulate:tool_call=get_weather:{"city":"Oslo"}]'), mode="required").arguments == '{"city":""}'
    # They hold with no messages and with triggers off.
    assert decide([], mode="required", triggers=False).name == "get_weather"


def test_call_ids_are_unique_and_shaped_like_the_service():
    one, two = decide(user("x"), mode="required"), decide(user("x"), mode="required")
    assert one.call_id != two.call_id
    assert one.call_id.startswith("call_") and len(one.call_id) == len("call_") + 24
    assert set(one.call_id[5:]) <= set("0123456789abcdef")


def test_a_trigger_calls_a_declared_tool_from_the_last_user_message_only():
    assert decide(user("Please [simulate:tool_call=get_time] now")).name == "get_time"
    assert decide(user("[simulate:tool_call=get_weather]"), mode="function", forced=None).name == "get_weather"
    assert decide(user("[simulate:tool_call=not_declared]")) is None
    assert decide(user("[simulate:tool_call=get_time]"), triggers=False) is None
    assert decide([]) is None
    # Only the last message counts, and only when a user wrote it as plain text.
    earlier = [*user("[simulate:tool_call=get_time]"), {"role": "assistant", "content": "ok"}, *user("and now?")]
    assert decide(earlier) is None
    assert decide([{"role": "assistant", "content": "[simulate:tool_call=get_time]"}]) is None
    assert decide([{"role": "user", "content": [{"type": "text", "text": "[simulate:tool_call=get_time]"}]}]) is None
    assert decide([{"role": "user"}]) is None
    # Names may carry dots, dashes and underscores.
    odd = FunctionTool("a.b-c_9")
    assert decide(user("[simulate:tool_call=a.b-c_9]"), tools=(odd,)).name == "a.b-c_9"


def test_trigger_arguments_are_used_when_they_are_a_json_object():
    given = decide(user('[simulate:tool_call=get_weather:{"city":"Oslo","days":2}]'))
    assert json.loads(given.arguments) == {"city": "Oslo", "days": 2}
    assert given.arguments == '{"city":"Oslo","days":2}'
    # Nested braces and newlines are part of the arguments.
    nested = decide(user('[simulate:tool_call=get_time:{"at":{"zone":\n"UTC"}}] thanks'))
    assert json.loads(nested.arguments) == {"at": {"zone": "UTC"}}
    # Arguments that do not parse fall back to the schema's smallest instance.
    assert decide(user("[simulate:tool_call=get_weather:{not json}]")).arguments == '{"city":""}'
    assert decide(user("[simulate:tool_call=get_time:{oops}]")).arguments == "{}"


def test_arguments_are_always_a_json_object():
    for parameters in ({"type": "string"}, {"type": "array"}, {}, {"enum": [3]}):
        call = decide(user("x"), mode="required", tools=(FunctionTool("odd", parameters),))
        assert call.arguments == "{}", parameters
