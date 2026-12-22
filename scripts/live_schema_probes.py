"""Write the structured output probes of the live verification backlog, section 3, as request files.

    python scripts/live_schema_probes.py OUT_DIR MODEL

Each probe is NAME.request.json and NAME.path, plus an empty NAME.project for
one that belongs on the project endpoint. scripts/live_send.sh sends them in
name order and scripts/live_fixture.py reads the result. Names start with a
group number, so the priority question (group 1) is answered first.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

Json = dict[str, Any]


def closed(properties: Json, **more: Any) -> Json:
    """A strict object: closed, with every property required."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
        **more,
    }


TEXT: Json = {"type": "string"}
NUMBER: Json = {"type": "integer"}
WORDS: Json = {"type": "array", "items": TEXT}

PRIORITY: dict[str, Json] = {
    "pattern": closed({"v": TEXT | {"pattern": "^[a-z]+$"}}),
    "format": closed({"v": TEXT | {"format": "date-time"}}),
    "minimum": closed({"v": NUMBER | {"minimum": 1}}),
    "minItems": closed({"v": WORDS | {"minItems": 1}}),
}
# The rest of app/tools.py:STRICT_UNSUPPORTED, each where the keyword has meaning.
KEYWORDS: dict[str, Json] = {
    "format-uuid": closed({"v": TEXT | {"format": "uuid"}}),
    "format-unknown": closed({"v": TEXT | {"format": "no-such-format"}}),
    "minLength": closed({"v": TEXT | {"minLength": 1}}),
    "maxLength": closed({"v": TEXT | {"maxLength": 9}}),
    "maximum": closed({"v": NUMBER | {"maximum": 9}}),
    "exclusiveMinimum": closed({"v": NUMBER | {"exclusiveMinimum": 0}}),
    "multipleOf": closed({"v": NUMBER | {"multipleOf": 2}}),
    "maxItems": closed({"v": WORDS | {"maxItems": 2}}),
    "uniqueItems": closed({"v": WORDS | {"uniqueItems": True}}),
    "contains": closed({"v": WORDS | {"contains": TEXT}}),
    "minContains": closed({"v": WORDS | {"minContains": 1}}),
    "maxContains": closed({"v": WORDS | {"maxContains": 1}}),
    "unevaluatedItems": closed({"v": WORDS | {"unevaluatedItems": False}}),
    "patternProperties": closed({"v": TEXT}, patternProperties={"^x": TEXT}),
    "unevaluatedProperties": closed({"v": TEXT}, unevaluatedProperties=False),
    "propertyNames": closed({"v": TEXT}, propertyNames={"pattern": "^v$"}),
    "minProperties": closed({"v": TEXT}, minProperties=1),
    "maxProperties": closed({"v": TEXT}, maxProperties=1),
    "dependentRequired": closed({"v": TEXT}, dependentRequired={"v": ["v"]}),
    "dependentSchemas": closed({"v": TEXT}, dependentSchemas={"v": {}}),
    "allOf": closed({"v": {"allOf": [TEXT]}}),
    "oneOf": closed({"v": {"oneOf": [TEXT, NUMBER]}}),
    "not": closed({"v": TEXT | {"not": {"const": "x"}}}),
    "if-then-else": closed({"v": TEXT | {"if": {"const": "x"}, "then": {}, "else": {}}}),
}
RULES: dict[str, Json] = {
    "open": {"type": "object", "properties": {"v": TEXT}, "required": ["v"]},
    "optional": {"type": "object", "properties": {"v": TEXT}, "required": [], "additionalProperties": False},
    "root-anyof": {"anyOf": [closed({"v": TEXT}), closed({"w": TEXT})]},
    "root-array": WORDS,
}


def nested(levels: int, *, arrays: bool = False) -> Json:
    schema = closed({"v": TEXT})
    for _ in range(levels - 1):
        schema = closed({"v": {"type": "array", "items": schema} if arrays else schema})
    return schema


def many(count: int) -> Json:
    return closed({f"p{number}": TEXT for number in range(count)})


LIMITS: dict[str, Json] = {
    "depth-5": nested(5),
    "depth-6": nested(6),
    "depth-11": nested(11),
    "depth-5-arrays": nested(5, arrays=True),
    "depth-6-arrays": nested(6, arrays=True),
    "depth-defs": closed({"v": {"$ref": "#/$defs/d"}}, **{"$defs": {"d": nested(5)}}),
    "properties-101": many(101),
    "properties-101-defs": closed({"v": {"$ref": "#/$defs/d"}}, **{"$defs": {"d": many(100)}}),
}
LOOSE: dict[str, Json] = {
    "required-object": {"type": "object", "properties": {"v": TEXT}, "required": [{}]},
    "ref-missing": {"type": "object", "properties": {"v": {"$ref": "#/$defs/none"}}},
    "ref-loop": {
        "type": "object",
        "properties": {"v": {"$ref": "#/$defs/a"}},
        "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}},
    },
}

QUESTION = "Fill in the fields with short made-up values."
CHAT, RESPONSES = "/chat/completions", "/responses"


def probe(
    surface: str, model: str, schema: Json, strict: Any = True, budget: int = 16, **more: Any
) -> tuple[str, Json]:
    """A request that carries ``schema`` on one of the four surfaces; ``strict=None`` leaves the field out."""
    flag = {} if strict is None else {"strict": strict}
    if surface.startswith("chat"):
        body: Json = {
            "model": model,
            "messages": [{"role": "user", "content": QUESTION}],
            "max_completion_tokens": budget,
            "reasoning_effort": "none",
        }
        if surface == "chat-format":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "probe", "schema": schema, **flag},
            }
        else:
            body["tools"] = [{"type": "function", "function": {"name": "probe", "parameters": schema, **flag}}]
            body["tool_choice"] = "required"
        return CHAT, body | more
    body = {"model": model, "input": QUESTION, "max_output_tokens": budget, "reasoning": {"effort": "none"}}
    if surface == "responses-format":
        body["text"] = {"format": {"type": "json_schema", "name": "probe", "schema": schema, **flag}}
    else:
        body["tools"] = [{"type": "function", "name": "probe", "parameters": schema, **flag}]
        body["tool_choice"] = "required"
    return RESPONSES, body | more


SURFACES = ("responses-format", "responses-tool", "chat-format", "chat-tool")


Named = Iterator[tuple[str, tuple[str, Json]]]


def _priority_and_rules(model: str) -> Named:
    for surface in SURFACES:
        for name, schema in PRIORITY.items():
            yield f"1-{name}-{surface}", probe(surface, model, schema)
        for name, schema in RULES.items():
            yield f"2-{name}-{surface}", probe(surface, model, schema)


def _on_the_project(model: str) -> Named:
    for surface in SURFACES[:2]:
        for name, schema in (PRIORITY | {"open": RULES["open"]}).items():
            yield f"2-project-{name}-{surface}", probe(surface, model, schema)


def _keywords_and_limits(model: str) -> Named:
    for name, schema in KEYWORDS.items():
        yield f"3-{name}", probe("responses-format", model, schema)
    for name, schema in LIMITS.items():
        yield f"4-{name}", probe("responses-format", model, schema)


def _not_strict(model: str) -> Named:
    for surface in ("responses-tool", "chat-tool"):
        for name, schema in LOOSE.items():
            yield f"5-{name}-{surface}", probe(surface, model, schema, strict=False)
        yield f"5-strict-text-{surface}", probe(surface, model, closed({"v": TEXT}), strict="yes")
        yield f"5-strict-absent-{surface}", probe(surface, model, RULES["optional"], strict=None)
        yield f"5-strict-parallel-{surface}", probe(surface, model, closed({"v": TEXT}), parallel_tool_calls=True)


def _budgets(model: str) -> Named:
    answer = closed({"title": TEXT, "steps": {"type": "array", "items": TEXT}, "summary": TEXT})
    for surface in SURFACES:
        for budget in (16, 40):
            yield f"6-budget-{budget}-{surface}", probe(surface, model, answer, budget=budget)
        yield f"6-budget-40-stream-{surface}", probe(surface, model, answer, budget=40, stream=True)
    thinking = {"responses-format": {"reasoning": {"effort": "high"}}, "chat-format": {"reasoning_effort": "high"}}
    for surface, effort in thinking.items():
        yield f"6-budget-reasoning-{surface}", probe(surface, model, answer, budget=64, **effort)
        yield f"6-budget-1-{surface}", probe(surface, model, answer, budget=1)


GROUPS = (_priority_and_rules, _on_the_project, _keywords_and_limits, _not_strict, _budgets)


def probes(model: str) -> dict[str, tuple[str, Json, bool]]:
    """Every probe by name: its path, its body and whether it goes to the project endpoint."""
    return {name: (path, body, group is _on_the_project) for group in GROUPS for name, (path, body) in group(model)}


def main() -> int:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    out, model = Path(sys.argv[1]), sys.argv[2]
    out.mkdir(parents=True, exist_ok=True)
    for name, (path, body, project) in probes(model).items():
        (out / f"{name}.request.json").write_text(json.dumps(body))
        (out / f"{name}.path").write_text(f"{path}\n")
        if project:
            (out / f"{name}.project").touch()
    print(f"{len(probes(model))} probes in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
