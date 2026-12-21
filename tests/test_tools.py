"""app.tools decided without HTTP: one case per rule in its docstring.

tests/test_tools_and_state.py shows the wire shapes these produce. This file
pins the decisions themselves, and `make mutation-gate` holds app.tools to
zero surviving mutants against it.
"""

from __future__ import annotations

import json

import pytest

from app.tools import (
    MAX_INSTANCE_VALUES,
    SERVICE_TIERS,
    FunctionTool,
    SchemaProblem,
    ToolCall,
    check_schema,
    closed_schema,
    decide_tool_call,
    schema_instance,
    served_tier,
    strict_by_default,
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
        ({"required": "a"}, "'a' is not of type 'array'."),
        ({"required": ["a", {}]}, "{} is not of type 'string'."),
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
            "1 is not of type 'array'.",
        ),
        ({"not": {"type": 3}}, "In context=('not',), 'type' must be a string or an array of strings."),
        ({"$ref": 7}, "In context=(), '$ref' must be a string."),
        (nest_items(65), "In context=" + repr(("items",) * 65) + ", the schema is nested more than 64 levels deep."),
    ],
)
def test_check_schema_names_a_malformed_member(schema, message):
    assert problem(schema) == message


@pytest.mark.parametrize(
    ("ref", "complaint"),
    [
        ("#/$defs/none", "does not resolve to a schema."),
        ("#/$defs/t/x", "does not resolve to a schema."),
        ("#/$defs/t/type", "does not resolve to a schema."),
        ("#/properties/u/anyOf/1", "does not resolve to a schema."),
        ("#/properties/u/anyOf/x", "does not resolve to a schema."),
        # ~01 is the key "~1", not a slash: ~1 is decoded before ~0.
        ("#/$defs/~01", "does not resolve to a schema."),
        ("#/$defs/a", "is circular: it never reaches a schema."),
        ("#/$defs/c", "is circular: it never reaches a schema."),
        ("#/$defs/self", "is circular: it never reaches a schema."),
    ],
)
def test_only_a_strict_schema_must_have_references_that_resolve(ref, complaint):
    schema = closed(
        {"r": {"$ref": ref}, "u": {"anyOf": [{"type": "string"}]}},
        **{
            "$defs": {
                "t": {"type": "string"},
                "/": {"type": "string"},
                "a": {"$ref": "#/$defs/b"},
                "b": {"$ref": "#/$defs/a"},
                "c": {"$ref": "#/$defs/a"},
                "self": {"$ref": "#/$defs/self"},
            }
        },
    )
    assert problem(schema, strict=True) == f"In context=('properties', 'r'), '$ref' {ref!r} {complaint}"
    check_schema(schema, strict=False)


def test_a_strict_schema_takes_references_that_resolve():
    schema = closed(
        {"p": {"$ref": "#/properties/u/anyOf/0"}, "s": {"$ref": "#/$defs/a~1b"}, "u": {"anyOf": [{"type": "string"}]}},
        **{"$defs": {"a/b": {"$ref": "#/$defs/t~0x"}, "t~x": {"type": "string"}}},
    )
    check_schema(schema, strict=True)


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
    "unevaluatedProperties",
    "propertyNames",
    "minProperties",
    "maxProperties",
    "unevaluatedItems",
    "contains",
    "minContains",
    "maxContains",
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
    value = [{}] if keyword in ("allOf", "oneOf") else {"type": "null"} if keyword == "not" else 1
    schema = closed({"a": {"type": "string", keyword: value}})
    where = "context=('properties', 'a'), "
    complaint = "Unsupported keywords ('not',)." if keyword == "not" else f"'{keyword}' is not permitted."
    assert problem(schema, strict=True) == (where if keyword == "not" else f"In {where}") + complaint
    check_schema(schema, strict=False)


@pytest.mark.parametrize("kind", ["string", "number", "boolean", "integer", "array", "null"])
def test_a_strict_schema_takes_each_supported_type(kind):
    check_schema(closed({"a": {"type": kind}, "b": {"type": [kind, "null"]}}), strict=True)


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        ({"type": "array"}, "schema must be a JSON Schema of 'type: \"object\"', got 'type: \"array\"'."),
        ({"type": ["object"]}, "schema must be a JSON Schema of 'type: \"object\"', got 'type: \"['object']\"'."),
        (
            {"properties": {}, "additionalProperties": False},
            "schema must be a JSON Schema of 'type: \"object\"', got 'type: \"None\"'.",
        ),
        (
            closed({}, anyOf=[closed({})]),
            "In context=(), 'anyOf' is not permitted.",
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
            "In context=('properties', 'a'), schema must have a 'type' key.",
        ),
        (closed({"a": {"const": "x"}}), "In context=('properties', 'a'), schema must have a 'type' key."),
        (
            closed({"a": {"type": "string", "not": {"const": "x"}}}),
            "In context=('properties', 'a', 'not'), schema must have a 'type' key.",
        ),
        (
            closed({"a": {"type": "string", "format": "uri"}}),
            "In context=('properties', 'a'), 'uri' is not a valid format.",
        ),
        (
            closed({"a": {"type": "object"}}),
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
            nest_objects(11),
            "11 levels of nesting exceeds limit of 10.",
        ),
        (
            closed({"rows": {"type": "array", "items": nest_objects(10)}}),
            "11 levels of nesting exceeds limit of 10.",
        ),
        (
            closed({"either": {"anyOf": [nest_objects(10), {"type": "null"}]}}),
            "11 levels of nesting exceeds limit of 10.",
        ),
        (
            closed(
                {f"p{n}": {"type": "string"} for n in range(5000)},
                **{"$defs": {"d": closed({"x": {"type": "string"}})}},
            ),
            "In context=('$defs', 'd'), the schema has more than 5000 object properties.",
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
        nest_objects(10),
        closed({"rows": {"type": "array", "items": nest_objects(9)}}),
        closed({"either": {"anyOf": [nest_objects(9), {"type": "null"}]}}),
        # A definition is its own schema: its objects count from the top again.
        closed({"d": {"$ref": "#/$defs/deep"}}, **{"$defs": {"deep": nest_objects(10)}}),
        closed({"d": {"$ref": "#/definitions/deep"}}, definitions={"deep": nest_objects(10)}),
        closed(
            {f"p{n}": {"type": "string"} for n in range(4999)}, **{"$defs": {"d": closed({"x": {"type": "string"}})}}
        ),
        closed(
            {"next": {"anyOf": [{"$ref": "#"}, {"type": "null"}]}, "items": {"type": "array", "items": {"$ref": "#"}}}
        ),
        closed({"unit": {"type": ["string", "null"], "enum": ["F", "C"]}, "kind": {"type": "string", "const": "x"}}),
        closed({"a": {"enum": ["x", 1]}}),
        closed({"a": {"type": "string", "minLength": 1, "maxLength": 9, "pattern": "^x", "format": "date-time"}}),
        closed({"a": {"type": "number", "minimum": 0, "maximum": 9, "exclusiveMinimum": 0, "multipleOf": 2}}),
        closed({"a": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 2}}),
        closed({"a": {"type": "string"}}, patternProperties={"^x": {"type": "string"}}),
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


def test_a_tool_that_does_not_say_is_made_strict_where_its_schema_allows():
    loose = {
        "type": "object",
        "properties": {
            "rows": {"type": "array", "items": {"type": "object", "properties": {"properties": {"type": "string"}}}},
            "either": {"anyOf": [{"type": ["object", "null"], "properties": {"b": {"$ref": "#/$defs/t"}}}]},
        },
        "required": ["rows"],
        "$defs": {"t": {"type": "object"}},
        "definitions": {"u": {"type": "object"}},
    }
    before = json.dumps(loose)
    assert strict_by_default(loose) == closed(
        {
            "rows": {"type": "array", "items": closed({"properties": {"type": "string"}})},
            "either": {"anyOf": [{**closed({"b": {"$ref": "#/$defs/t"}}), "type": ["object", "null"]}]},
        },
        **{"$defs": {"t": {"type": "object", "required": [], "additionalProperties": False}}},
        definitions={"u": {"type": "object", "required": [], "additionalProperties": False}},
    )
    assert json.dumps(loose) == before  # the request is not changed
    # What closing cannot bring inside the subset stays as it was.
    assert strict_by_default({"type": "object", "additionalProperties": True}) is None
    assert strict_by_default({"type": "object", "properties": {"a": {"oneOf": [{"type": "string"}]}}}) is None


def test_closing_a_schema_can_leave_required_alone():
    schema = {"type": "object", "properties": {"a": {"type": "object"}}, "required": []}
    assert closed_schema(schema, require_all=False) == {
        "type": "object",
        "properties": {"a": {"type": "object", "additionalProperties": False}},
        "required": [],
        "additionalProperties": False,
    }


@pytest.mark.parametrize(
    ("limit", "arguments", "cut"),
    [(None, '{"a":"bcd"}', False), (3, '{"a":"bcd"}', False), (2, '{"a":"b', True), (0, "", True)],
)
def test_a_token_limit_cuts_a_call_mid_argument(limit, arguments, cut):
    call = ToolCall(call_id="call_1", name="f", arguments='{"a":"bcd"}')
    assert call.within(limit) == (ToolCall(call_id="call_1", name="f", arguments=arguments), cut)


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string", "format": "date-time"}, "2026-01-01T00:00:00Z"),
        ({"type": "string", "format": "time"}, "00:00:00Z"),
        ({"type": "string", "format": "date"}, "2026-01-01"),
        ({"type": "string", "format": "duration"}, "PT0S"),
        ({"type": "string", "format": "email"}, "user@example.com"),
        ({"type": "string", "format": "hostname"}, "example.com"),
        ({"type": "string", "format": "ipv4"}, "192.0.2.1"),
        ({"type": "string", "format": "ipv6"}, "2001:db8::1"),
        ({"type": "string", "format": "uuid"}, "00000000-0000-4000-8000-000000000000"),
        ({"type": "string", "format": "uri"}, ""),
        ({"type": "string", "format": ["uuid"]}, ""),
        ({"type": "string", "minLength": 1}, "x"),
        ({"type": "string", "minLength": 1024}, "x" * 1024),
        ({"type": "string", "minLength": 1025}, ""),
        ({"type": "string", "minLength": True}, ""),
        ({"type": "string", "minLength": -1}, ""),
        ({"type": "integer", "exclusiveMinimum": 0}, 1),
        ({"type": "integer", "exclusiveMinimum": 3, "minimum": 3}, 4),
        ({"type": "integer", "exclusiveMinimum": 3, "minimum": 5}, 5),
        ({"type": "integer", "maximum": -2}, -2),
        ({"type": "integer", "maximum": 0}, 0),
        ({"type": "integer", "maximum": 9}, 0),
        ({"type": "integer", "minimum": 2, "maximum": 9}, 2),
        ({"type": "integer", "minimum": -5, "maximum": -2}, -5),
        ({"type": "integer", "minimum": 1.5}, 2),
        ({"type": "integer", "maximum": -1.5}, -2),
        ({"type": "integer", "exclusiveMaximum": 0}, -1),
        ({"type": "integer", "exclusiveMaximum": 0, "maximum": 0}, -1),
        ({"type": "integer", "exclusiveMaximum": 3, "maximum": -4}, -4),
        ({"type": "integer", "exclusiveMaximum": -1.5}, -2),
        # What tests/test_schema_oracle.py found: a step was read from the schema and never kept to.
        ({"type": "integer", "exclusiveMinimum": 0, "multipleOf": 2}, 2),
        ({"type": "integer", "exclusiveMinimum": 4, "multipleOf": 2}, 6),
        ({"type": "integer", "minimum": 4, "multipleOf": 2}, 4),
        ({"type": "integer", "minimum": 5, "multipleOf": 7}, 7),
        ({"type": "integer", "minimum": 1, "multipleOf": 1.5}, 3),
        ({"type": "integer", "maximum": -3, "multipleOf": 2}, -4),
        ({"type": "integer", "exclusiveMaximum": -4, "multipleOf": 2}, -6),
        ({"type": "integer", "minimum": 5, "multipleOf": 0}, 5),
        ({"type": "integer", "minimum": 5, "multipleOf": -2}, 5),
        ({"type": "number", "minimum": 0.15, "multipleOf": 0.1}, 0.2),
        ({"type": "number", "multipleOf": 0.5}, 0),
        ({"type": "number", "exclusiveMinimum": 1}, 2),
        ({"type": "number", "exclusiveMinimum": 1, "maximum": 1.5}, 1.25),
        ({"type": "number", "exclusiveMinimum": 1, "exclusiveMaximum": 2}, 1.5),
        ({"type": "number", "exclusiveMinimum": 1, "maximum": 9}, 2),
        ({"type": "number", "exclusiveMinimum": 1, "maximum": 2.5}, 2),
        ({"type": "number", "maximum": -1.5}, -1.5),
        ({"type": "number", "exclusiveMaximum": -1.5}, -2.5),
        ({"type": "number", "minimum": float("inf")}, 0),
    ],
)
def test_an_instance_meets_the_bounds_and_formats_a_client_would_parse(schema, expected):
    found = schema_instance(schema)
    assert found == expected and type(found) is type(expected)


def test_a_strict_format_must_be_a_name():
    assert problem(closed({"a": {"type": "string", "format": ["uuid"]}}), strict=True) == (
        "In context=('properties', 'a'), ['uuid'] is not a valid format."
    )


def test_objects_inside_not_count_towards_the_nesting_limit():
    schema = closed({"a": {"type": "string", "not": nest_objects(10)}})
    assert problem(schema, strict=True) == "11 levels of nesting exceeds limit of 10."


def test_properties_make_a_strict_schema_an_object_whatever_its_type_says():
    schema = closed({"a": {"anyOf": [{"type": "string"}], "properties": {"b": {"type": "string"}}}})
    assert problem(schema, strict=True) == (
        "In context=('properties', 'a'), 'additionalProperties' is required to be supplied and to be false."
    )


def test_a_trigger_takes_only_its_own_json():
    # A greedy match ran on to the last "}]" of the message, failed to parse, and built the arguments instead.
    two = decide(user('[simulate:tool_call=get_weather:{"city":"Oslo"}] then [simulate:tool_call=get_time:{"a":1}]'))
    assert (two.name, two.arguments) == ("get_weather", '{"city":"Oslo"}')
    assert decide(user('[simulate:tool_call=get_weather:{"city":"Oslo"}] note {x}]')).arguments == '{"city":"Oslo"}'
    assert decide(user('[simulate:tool_call=get_weather:{"city":"a}]b"}] ok')).arguments == '{"city":"a}]b"}'
    assert (
        decide(user('[simulate:tool_call=get_weather:{"c":{"d":[1,{"e":2}]}}]')).arguments == '{"c":{"d":[1,{"e":2}]}}'
    )


def test_a_trigger_whose_json_is_not_closed_by_a_bracket_builds_the_arguments():
    # What does not parse still calls the tool while a "}]" follows, as it always did.
    assert decide(user('[simulate:tool_call=get_weather:{"city":"Oslo"} x}]')).arguments == '{"city":""}'
    assert decide(user('[simulate:tool_call=get_weather:{"city":"Oslo"}}]')).arguments == '{"city":""}'
    # With no "}]" after it, it is not a trigger, and a later one is read.
    assert decide(user('[simulate:tool_call=get_weather:{"city":"Oslo"} x')) is None
    assert decide(user("[simulate:tool_call=get_weather:{oops [simulate:tool_call=get_time]")).name == "get_time"
    assert decide(user("[simulate:tool_call=get_weather [simulate:tool_call=get_time]")).name == "get_time"
    assert decide(user("[simulate:tool_call=get_weather:x] [simulate:tool_call=get_time]")).name == "get_time"
    assert decide(user("[simulate:tool_call=get_weather:{}]")).arguments == "{}"
    assert decide(user("[simulate:tool_call=get_weather:{}}]x}]")).arguments == '{"city":""}'


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_trigger_arguments_json_cannot_hold_are_built_instead(value):
    # ``arguments`` is a JSON document, and JSON has no NaN.
    assert decide(user(f'[simulate:tool_call=get_weather:{{"city":{value}}}]')).arguments == '{"city":""}'


def test_trigger_arguments_nested_past_the_stack_are_built_instead():
    deep = "[" * 100_000
    assert decide(user(f'[simulate:tool_call=get_weather:{{"city":{deep}}}]')).arguments == '{"city":""}'


def test_reading_triggers_takes_time_in_proportion_to_the_message():
    import time

    def seconds(count: int) -> float:
        content = "[simulate:tool_call=get_weather:{" * count
        started = time.perf_counter()
        assert decide(user(content)) is None
        return time.perf_counter() - started

    # Each start scanned to the end: 16,000 took 1.5 s. Linear, it is a few milliseconds.
    assert seconds(16_000) < 0.5


def test_two_tools_of_one_name_are_the_first_however_it_is_chosen():
    first = FunctionTool("f", {"type": "object", "properties": {"one": {"type": "integer"}}, "required": ["one"]})
    second = FunctionTool("f", {"type": "object", "properties": {"two": {"type": "integer"}}, "required": ["two"]})
    both = (first, second)
    assert decide(user("x"), mode="required", tools=both).arguments == '{"one":0}'
    assert decide(user("x"), mode="function", forced="f", tools=both).arguments == '{"one":0}'
    assert decide(user("[simulate:tool_call=f]"), tools=both).arguments == '{"one":0}'


def test_schema_instance_follows_a_ref_as_far_as_the_check_does():
    # One hop was followed, with no escapes and no list indexes, so a schema the strict check took got null.
    chain = {
        "type": "object",
        "properties": {"a": {"$ref": "#/$defs/b"}},
        "$defs": {"b": {"$ref": "#/$defs/c"}, "c": {"$ref": "#/$defs/d"}, "d": {"type": "string"}},
    }
    assert schema_instance(chain) == {"a": ""}
    escaped = {"type": "object", "properties": {"s": {"$ref": "#/$defs/a~1b~0c"}}, "$defs": {"a/b~c": {"const": 7}}}
    assert schema_instance(escaped) == {"s": 7}
    indexed = {
        "type": "object",
        "properties": {"p": {"$ref": "#/properties/u/anyOf/1"}, "u": {"anyOf": [{"type": "null"}, {"const": "x"}]}},
    }
    assert schema_instance(indexed) == {"p": "x", "u": None}
    assert schema_instance({"type": "object", "properties": {"me": {"$ref": "#"}}}) == {
        "me": {"me": {"me": {"me": {"me": {"me": {"me": {"me": {"me": None}}}}}}}}
    }


@pytest.mark.parametrize(
    "defs",
    [
        {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}},
        {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/c"}, "c": {"$ref": "#/$defs/b"}},
        {"a": {"$ref": "#/$defs/a"}},
        {"a": {"$ref": "#/$defs/b"}, "b": 3},
    ],
)
def test_refs_that_only_name_each_other_yield_null(defs):
    assert schema_instance({"type": "object", "properties": {"x": {"$ref": "#/$defs/a"}}, "$defs": defs}) == {"x": None}


def _values(found) -> int:
    if isinstance(found, dict):
        return 1 + sum(_values(value) for value in found.values())
    if isinstance(found, list):
        return 1 + sum(_values(value) for value in found)
    return 1


def test_schema_instance_stops_growing_at_its_limit():
    # Arrays of 8 nested 7 deep made a 22 MB answer from a 400-byte schema.
    schema: dict = {"type": "string", "minLength": 1}
    for _ in range(7):
        schema = {"type": "array", "minItems": 8, "items": schema}
    found = schema_instance(schema)
    assert _values(found) == MAX_INSTANCE_VALUES == 10_000
    # Filled in the schema's order: the first branch whole, the rest left out once the room is gone.
    first = found
    for _ in range(7):
        first = first[0]
    assert first == "x"
    assert len(found[0][0][0]) == 8 and len(found) < 8

    wide = {"type": "object", "properties": {f"p{n}": {"type": "boolean"} for n in range(MAX_INSTANCE_VALUES + 5)}}
    answer = schema_instance(wide)
    assert len(answer) == MAX_INSTANCE_VALUES - 1
    assert list(answer)[-1] == f"p{MAX_INSTANCE_VALUES - 2}"
    # One schema's limit is not the next one's.
    assert _values(schema_instance(schema)) == MAX_INSTANCE_VALUES


def test_schema_instance_under_its_limit_is_whole():
    schema: dict = {"type": "integer"}
    for _ in range(4):
        schema = {"type": "array", "minItems": 8, "items": schema}
    assert _values(schema_instance(schema)) == 1 + 8 + 64 + 512 + 4096


def test_a_trigger_needs_its_closing_bracket_after_it_not_before():
    assert decide(user("x}] [simulate:tool_call=get_weather:{oops")) is None
    assert decide(user("a}] [simulate:tool_call=get_weather:{oops} x}]")).arguments == '{"city":""}'


def test_schema_instance_reads_refs_from_the_root_it_is_given():
    assert schema_instance({"$ref": "#/$defs/a"}, {"$defs": {"a": {"const": 5}}}) == 5
