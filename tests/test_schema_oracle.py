"""Generated structured answers, judged by the jsonschema library instead of by this repository's tests.

Hypothesis builds strict schemas from the keywords live accepted; whatever
``check_schema`` takes, ``schema_instance`` must answer with a value the
library says fits. Both sides of a hand-written test can share one mistake
about JSON Schema. This one cannot.

Two limits are known and left out of the generated schemas: ``pattern`` is
never met, and an array is never longer than eight items.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from jsonschema import Draft202012Validator

from app.tools import STRICT_FORMATS, check_schema, schema_instance
from tests.conftest import API_HEADERS

JUDGE = Draft202012Validator.FORMAT_CHECKER
NAMES = st.sampled_from(["a", "b", "type", "properties", "$ref", "required", "naïve", "with space"])


def judged(schema: dict[str, Any], value: Any) -> list[str]:
    """What the library has against ``value``; nothing when it fits."""
    Draft202012Validator.check_schema(schema)
    return [error.message for error in Draft202012Validator(schema, format_checker=JUDGE).iter_errors(value)]


def _bounds(draw: st.DrawFn, low: str, high: str, least: int, most: int) -> dict[str, int]:
    """Neither, either or both of two limits, never crossed."""
    first, second = sorted(draw(st.tuples(st.integers(least, most), st.integers(least, most))))
    return {name: value for name, value in ((low, first), (high, second)) if draw(st.booleans())}


@st.composite
def strings(draw: st.DrawFn) -> dict[str, Any]:
    if draw(st.booleans()):
        return {"type": "string", "format": draw(st.sampled_from(sorted(STRICT_FORMATS)))}
    return {"type": "string", **_bounds(draw, "minLength", "maxLength", 0, 40)}


@st.composite
def numbers(draw: st.DrawFn) -> dict[str, Any]:
    """Bounds at least one step apart, so that a fitting value exists."""
    kind = draw(st.sampled_from(["integer", "number"]))
    step = draw(st.sampled_from([None, 1, 2, 5, 7] + ([0.5, 0.25] if kind == "number" else [])))
    low = draw(st.integers(-50, 50))
    high = low + 2 * int(max(step or 1, 1)) + draw(st.integers(0, 20))
    schema: dict[str, Any] = {"type": kind, **({} if step is None else {"multipleOf": step})}
    if draw(st.booleans()):
        schema[draw(st.sampled_from(["minimum", "exclusiveMinimum"]))] = low
    if draw(st.booleans()):
        schema[draw(st.sampled_from(["maximum", "exclusiveMaximum"]))] = high
    return schema


@st.composite
def arrays(draw: st.DrawFn, children: st.SearchStrategy[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "array", "items": draw(children), **_bounds(draw, "minItems", "maxItems", 0, 8)}


def closed(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


LEAVES = st.one_of(
    strings(),
    numbers(),
    st.sampled_from([{"type": "boolean"}, {"type": "null"}, {"type": ["string", "null"]}, {"$ref": "#/$defs/shared"}]),
    st.lists(st.sampled_from(["x", "y", 3, None, True]), min_size=1, unique_by=repr).map(lambda found: {"enum": found}),
    st.sampled_from(["x", ""]).map(lambda value: {"type": "string", "const": value}),
)
MEMBERS = st.recursive(
    LEAVES,
    lambda children: st.one_of(
        arrays(children),
        st.dictionaries(NAMES, children, max_size=3).map(closed),
        st.lists(children, min_size=1, max_size=3).map(lambda found: {"anyOf": found}),
    ),
    max_leaves=8,
)
SCHEMAS = st.builds(
    lambda properties, shared: {**closed(properties), "$defs": {"shared": shared}},
    st.dictionaries(NAMES, MEMBERS, max_size=4),
    st.one_of(strings(), numbers(), st.just(closed({"n": {"type": "integer"}}))),
)


@given(SCHEMAS)
def test_an_answer_to_a_strict_schema_fits_it(schema):
    check_schema(schema, strict=True)
    value = schema_instance(schema)
    assert judged(schema, value) == [], value
    assert json.loads(json.dumps(value)) == value


@pytest.mark.contract("AOAI-CHAT-STRUCTURED")
@given(schema=SCHEMAS)
@settings(max_examples=40)
def test_what_a_client_parses_out_of_a_reply_fits_the_schema_it_sent(shared_client, schema):
    text = {"format": {"type": "json_schema", "name": "s", "strict": True, "schema": schema}}
    body = {"model": "gpt-demo", "input": "x", "text": text}
    reply = shared_client.post("/openai/v1/responses", headers=API_HEADERS, json=body)
    assert reply.status_code == 200, reply.text
    assert judged(schema, json.loads(reply.json()["output_text"])) == []


@pytest.mark.parametrize("name", sorted(STRICT_FORMATS))
def test_the_judge_knows_every_format_it_is_asked_about(name):
    # A format the library has no checker for would pass anything.
    assert name in JUDGE.checkers
    assert judged({"type": "string", "format": name}, "not one \x00") != []
