"""Function calling and structured output, decided without a model.

No model runs here, so nothing can judge that a prompt needs a tool. A tool
call is produced only when the request makes one certain:

- ``tool_choice`` names a function, or is ``"required"`` (the first declared
  tool is called);
- or the last message is a user message carrying
  ``[simulate:tool_call=<name>]`` or ``[simulate:tool_call=<name>:{json}]``
  for a declared tool, with ``tool_choice`` ``"auto"`` or absent.

Arguments are the trigger's JSON when it gives any, else the smallest value
that fits the function's ``parameters`` schema. Structured output
(``json_schema``) is built from its schema the same way, its properties in
the schema's order. Both are shapes for a client to parse, not answers.

Every schema a request carries is checked first (``check_schema``): its
members must have the types JSON Schema gives them, at any depth, and a
``strict`` one must keep to Microsoft's structured output subset.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Any, TypeGuard

# A trigger as far as its tool's name. What follows is read by ``_trigger``: one pattern for the
# whole of it ran on to the last "}]" of the message, and took as long as the message squared.
_TOOL_TRIGGER_RE = re.compile(r"\[simulate:tool_call=([A-Za-z0-9_.-]+)")
_MAX_SCHEMA_DEPTH = 8

SERVICE_TIERS = ("auto", "default", "flex", "priority")


@dataclass(frozen=True)
class FunctionTool:
    name: str
    parameters: dict[str, Any] | None = None


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str  # a JSON document, as the wire carries it

    def within(self, max_tokens: int | None) -> tuple[ToolCall, bool]:
        """The call as a token limit leaves it, and whether its arguments were cut, mid-JSON as live cuts them."""
        room = len(self.name + self.arguments) if max_tokens is None else max_tokens * 4
        arguments = self.arguments[: max(0, room - len(self.name))]
        return replace(self, arguments=arguments), arguments != self.arguments

    def chat_message_call(self) -> dict[str, Any]:
        return {"id": self.call_id, "type": "function", "function": {"name": self.name, "arguments": self.arguments}}


def served_tier(requested: str) -> str:
    """The tier a response reports: ``auto`` resolves to ``default``."""
    return "default" if requested == "auto" else requested


def _resolve_ref(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    """The schema a local ``$ref`` comes to, through any others on the way; ``{}`` when it comes to none."""
    seen: set[str] = set()
    while _local(ref := schema.get("$ref")):
        target = None if ref in seen else _pointer(ref, root)
        if not isinstance(target, dict):
            return {}
        seen.add(ref)
        schema = target
    return schema


# How deep the request-boundary check walks a schema before refusing it; a
# bound, so no request can make it recurse without limit.
MAX_SCHEMA_WALK_DEPTH = 64
# What a live gpt-6.1-terra held a strict schema to on 15 December 2026
# (tests/fixtures/live_schema.json). Microsoft's documentation names a smaller
# subset: 5 levels, 100 properties and none of the length, range, pattern or
# format keywords. Live took all of those, 6 levels and 101 properties.
STRICT_MAX_OBJECT_DEPTH = 10
STRICT_MAX_PROPERTIES = 5000  # OpenAI's documented limit; live was not taken past 101
STRICT_TYPES = ("string", "number", "boolean", "integer", "object", "array", "null")
# OpenAI's documented list; date-time and uuid were recorded, and an unknown name was refused.
# Each has the value a generated answer gives it, so a client that parses the format can.
STRICT_FORMATS = {
    "date-time": "2026-01-01T00:00:00Z",
    "time": "00:00:00Z",
    "date": "2026-01-01",
    "duration": "PT0S",
    "email": "user@example.com",
    "hostname": "example.com",
    "ipv4": "192.0.2.1",
    "ipv6": "2001:db8::1",
    "uuid": "00000000-0000-4000-8000-000000000000",
}
# The longest string built to meet a ``minLength``; a longer one is not met.
_MAX_FILLER = 1024
# Keywords a strict schema may not use.
STRICT_UNSUPPORTED = (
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
)


class SchemaProblem(ValueError):
    """Why a request's JSON Schema cannot be used; ``str()`` is the sentence after "Invalid schema for ...: "."""

    def __init__(self, path: tuple[str | int, ...] | None, complaint: str) -> None:
        """``path`` is None for a complaint the live service makes without saying where."""
        super().__init__(complaint if path is None else f"In context={path!r}, {complaint}")


def _local(ref: Any) -> TypeGuard[str]:
    """True for a reference into the request's own schema: ``#`` or a ``#/`` pointer."""
    return isinstance(ref, str) and (ref == "#" or ref.startswith("#/"))


def _pointer(ref: str, root: Any) -> Any:
    """What a local reference (``#`` or ``#/a/b``) names in ``root``; None when it names nothing."""
    node = root
    for part in ref[2:].split("/") if ref != "#" else ():
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict):
            node = node.get(part)
        elif isinstance(node, list) and part.isdecimal() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


class _SchemaCheck:
    """One walk over a request's schema: member types everywhere, and Microsoft's strict subset when asked.

    References are resolved but not followed, so a recursive schema is walked
    once; every keyword's members sit under the schema that holds them.
    """

    def __init__(self, root: dict[str, Any], *, strict: bool) -> None:
        self.root = root
        self.strict = strict
        self.properties = 0

    def schema(self, node: Any, path: tuple[str | int, ...], objects: int) -> None:
        if isinstance(node, bool) and not self.strict:
            return  # true and false are schemas too: anything, and nothing
        if not isinstance(node, dict):
            raise SchemaProblem(path, "a schema must be a JSON Schema object.")
        if len(path) > MAX_SCHEMA_WALK_DEPTH:
            raise SchemaProblem(path, f"the schema is nested more than {MAX_SCHEMA_WALK_DEPTH} levels deep.")
        types = _types(node, path)
        _check_required(node)
        if "$ref" in node:
            self.reference(node["$ref"], path)
        if not isinstance(node.get("properties", {}), dict):
            raise SchemaProblem(path, "'properties' must be an object of schemas.")
        if self.strict:
            objects = self.strict_subset(node, types or [], path, objects)
        for steps, member in self.members(node, path):
            # A definition is its own schema, so its objects count from the top again.
            self.schema(member, (*path, *steps), 0 if steps[0] in ("$defs", "definitions") else objects)

    def members(self, node: dict[str, Any], path: tuple[str | int, ...]) -> Iterator[tuple[tuple[str | int, ...], Any]]:
        """Each schema ``node`` holds, with the context steps that lead to it."""
        for keyword, shape in _MEMBER_KEYWORDS:
            for key, member in _keyword_members(node, keyword, shape, path):
                yield (keyword, key), member
        yield from self.items(node)
        for keyword in ("additionalProperties", "not"):
            if keyword in node and not isinstance(node[keyword], bool):
                yield (keyword,), node[keyword]

    def items(self, node: dict[str, Any]) -> Iterator[tuple[tuple[str | int, ...], Any]]:
        items = node.get("items")
        if isinstance(items, list) and not self.strict:
            for index, item in enumerate(items):  # the older tuple form
                yield ("items", index), item
        elif "items" in node:
            yield ("items",), items

    def reference(self, ref: Any, path: tuple[str | int, ...]) -> None:
        if not isinstance(ref, str):
            raise SchemaProblem(path, "'$ref' must be a string.")
        if not self.strict:
            return  # live took references that name nothing, or only each other
        if not _local(ref):
            raise SchemaProblem(path, f"'$ref' {ref!r} is not supported; only local references ('#...') are.")
        seen = {ref}
        target = _pointer(ref, self.root)
        while isinstance(target, dict) and _local(target.get("$ref")):
            if target["$ref"] in seen:
                raise SchemaProblem(path, f"'$ref' {ref!r} is circular: it never reaches a schema.")
            seen.add(target["$ref"])
            target = _pointer(target["$ref"], self.root)
        if not isinstance(target, dict):
            raise SchemaProblem(path, f"'$ref' {ref!r} does not resolve to a schema.")

    def strict_subset(self, node: dict[str, Any], types: list[str], path: tuple[str | int, ...], objects: int) -> int:
        """Refuse what strict structured outputs cannot represent; return the object depth here."""
        if not path and node.get("type") != "object":
            raise SchemaProblem(
                None, f"schema must be a JSON Schema of 'type: \"object\"', got 'type: \"{node.get('type')}\"'."
            )
        if isinstance(node.get("not"), dict):
            self.schema(node["not"], (*path, "not"), objects)  # live complained of what is inside first
        _strict_keywords(node, types, path)
        if "object" not in types and "properties" not in node:
            return objects
        objects += 1
        if objects > STRICT_MAX_OBJECT_DEPTH:
            raise SchemaProblem(None, f"{objects} levels of nesting exceeds limit of {STRICT_MAX_OBJECT_DEPTH}.")
        properties = _closed_properties(node, path)
        self.properties += len(properties)
        if self.properties > STRICT_MAX_PROPERTIES:
            raise SchemaProblem(path, f"the schema has more than {STRICT_MAX_PROPERTIES} object properties.")
        return objects


# The keywords whose members are schemas: by name in an object, by place in an array.
_MEMBER_KEYWORDS: tuple[tuple[str, type], ...] = (
    ("properties", dict),
    ("$defs", dict),
    ("definitions", dict),
    ("anyOf", list),
    ("oneOf", list),
    ("allOf", list),
)


def _types(node: dict[str, Any], path: tuple[str | int, ...]) -> list[str] | None:
    """The node's ``type`` as a list; None when it has none."""
    kind = node.get("type")
    types = [kind] if isinstance(kind, str) else kind
    if "type" in node and not (isinstance(types, list) and all(isinstance(name, str) for name in types)):
        raise SchemaProblem(path, "'type' must be a string or an array of strings.")
    return types


def _check_required(node: dict[str, Any]) -> None:
    required = node.get("required")
    if "required" in node and not isinstance(required, list):
        raise SchemaProblem(None, f"{required!r} is not of type 'array'.")
    for name in required or []:
        if not isinstance(name, str):
            raise SchemaProblem(None, f"{name!r} is not of type 'string'.")


def _keyword_members(node: dict[str, Any], keyword: str, shape: type, path: tuple[str | int, ...]) -> Iterator[Any]:
    """The (key, schema) pairs under an object keyword, or (index, schema) under an array one."""
    if keyword not in node:
        return
    held = node[keyword]
    if not isinstance(held, shape):
        kind = "object" if shape is dict else "array"
        raise SchemaProblem(path, f"'{keyword}' must be an {kind} of schemas.")
    yield from held.items() if isinstance(held, dict) else enumerate(held)


def _strict_keywords(node: dict[str, Any], types: list[str], path: tuple[str | int, ...]) -> None:
    for keyword in STRICT_UNSUPPORTED:
        if keyword == "not" and keyword in node and "type" in node:
            # Live worded this one differently, once its own type was there.
            raise SchemaProblem(None, f"context={path!r}, Unsupported keywords ('not',).")
        if keyword in node:
            raise SchemaProblem(path, f"'{keyword}' is not permitted.")
    if not any(keyword in node for keyword in ("type", "$ref", "anyOf", "enum")):
        raise SchemaProblem(path, "schema must have a 'type' key.")
    if "format" in node and not (isinstance(node["format"], str) and node["format"] in STRICT_FORMATS):
        raise SchemaProblem(path, f"{node['format']!r} is not a valid format.")
    for name in types:
        if name not in STRICT_TYPES:
            raise SchemaProblem(path, f"type '{name}' is not supported in a strict schema.")
    if not path and "anyOf" in node:
        raise SchemaProblem(path, "'anyOf' is not permitted.")


def _closed_properties(node: dict[str, Any], path: tuple[str | int, ...]) -> dict[str, Any]:
    """A strict object's properties, once it is closed and requires every one."""
    if node.get("additionalProperties") is not False:
        raise SchemaProblem(path, "'additionalProperties' is required to be supplied and to be false.")
    properties = node.get("properties", {})
    required = node.get("required", [])
    missing = [name for name in properties if name not in required]
    if missing:
        raise SchemaProblem(
            path,
            "'required' is required to be supplied and to be an array including every key in properties. "
            f"Missing {missing[0]!r}.",
        )
    return properties


def check_schema(schema: dict[str, Any], *, strict: bool) -> None:
    """Raise SchemaProblem for a schema a request may not carry.

    Every schema has its members checked, at any depth: ``required`` a list
    of strings, ``properties`` and definitions objects of schemas, ``items``
    and combinators schemas. A strict one must also keep to the structured
    output subset: a closed object at the root, every object closed with
    every property required, no unsupported keyword or format, references
    that resolve within the schema, at most ten levels of objects and 5,000
    properties.
    """
    _SchemaCheck(schema, strict=strict).schema(schema, (), 0)


def closed_schema(schema: Any, *, require_all: bool) -> Any:
    """A copy of ``schema`` with ``additionalProperties: false`` on each object that does not say.

    ``require_all`` also makes every property required. Only schemas are
    changed, so a property called "properties" or a ``const`` object is not.
    """
    if not isinstance(schema, dict):
        return schema
    found = dict(schema)
    for keyword in ("properties", "$defs", "definitions"):
        if isinstance(found.get(keyword), dict):
            found[keyword] = {
                name: closed_schema(member, require_all=require_all) for name, member in found[keyword].items()
            }
    if isinstance(found.get("anyOf"), list):
        found["anyOf"] = [closed_schema(member, require_all=require_all) for member in found["anyOf"]]
    if "items" in found:
        found["items"] = closed_schema(found["items"], require_all=require_all)
    kind = found.get("type")
    if kind == "object" or (isinstance(kind, list) and "object" in kind):
        found.setdefault("additionalProperties", False)
        if require_all:
            found["required"] = list(found.get("properties") or {})
    return found


def strict_by_default(schema: dict[str, Any]) -> dict[str, Any] | None:
    """``schema`` as the Responses API holds a tool that does not say ``strict``, or None where it cannot be strict.

    Live closed the schema, required every property and reported ``strict:
    true``. Staying loose when the closed schema is still outside the subset
    follows OpenAI's documentation and has not been recorded.
    """
    closed = closed_schema(schema, require_all=True)
    try:
        check_schema(closed, strict=True)
    except SchemaProblem:
        return None
    return closed


# The most values one answer is built from. Past it nothing more is written: arrays of eight, a few
# deep, or references to one wide object made megabytes from a schema of a few hundred bytes.
MAX_INSTANCE_VALUES = 10_000


def schema_instance(schema: Any, root: Any = None, depth: int = 0) -> Any:
    """The smallest JSON value that fits ``schema``, for the keywords clients commonly send.

    It fits while the schema nests no deeper than ``_MAX_SCHEMA_DEPTH`` and
    needs no more than ``MAX_INSTANCE_VALUES`` values; past either it is cut short.
    """
    return _instance(schema, schema if root is None else root, depth, [MAX_INSTANCE_VALUES])


_NOTHING = object()


def _instance(schema: Any, root: Any, depth: int, room: list[int]) -> Any:
    """``schema_instance`` with ``room``, the values the whole answer may still hold, counted down in place."""
    room[0] -= 1
    if not isinstance(schema, dict) or depth > _MAX_SCHEMA_DEPTH:
        return None
    schema = _resolve_ref(schema, root)
    chosen = _chosen(schema, root, depth, room)
    if chosen is not _NOTHING:
        return chosen
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = kind[0] if kind else None
    if kind == "object" or (kind is None and isinstance(schema.get("properties"), dict)):
        return _object_instance(schema, root, depth, room)
    if kind == "array":
        return _array_instance(schema, root, depth, room)
    if kind == "string":
        return _string_instance(schema)
    if kind in ("integer", "number"):
        return _number_instance(schema, whole=kind == "integer")
    return False if kind == "boolean" else None


def _chosen(schema: dict[str, Any], root: Any, depth: int, room: list[int]) -> Any:
    """The value a ``const``, ``enum`` or combinator settles; ``_NOTHING`` when none does."""
    if "const" in schema:
        return schema["const"]
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    for keyword in ("anyOf", "oneOf", "allOf"):
        options = schema.get(keyword)
        if isinstance(options, list) and options:
            return _instance(options[0], root, depth + 1, room)
    return _NOTHING


def _object_instance(schema: dict[str, Any], root: Any, depth: int, room: list[int]) -> dict[str, Any]:
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    required = schema.get("required")
    # Properties come in the schema's order, which strict structured output keeps; `required` only selects.
    names = [name for name in properties if name in required] if isinstance(required, list) else list(properties)
    made: dict[str, Any] = {}
    for name in names:
        if room[0] <= 0:
            break
        made[name] = _instance(properties[name], root, depth + 1, room)
    return made


def _array_instance(schema: dict[str, Any], root: Any, depth: int, room: list[int]) -> list[Any]:
    count = schema.get("minItems")
    count = count if isinstance(count, int) and not isinstance(count, bool) and 1 <= count <= 8 else 0
    items: list[Any] = []
    while len(items) < count and room[0] > 0:
        items.append(_instance(schema.get("items"), root, depth + 1, room))
    return items


def _string_instance(schema: dict[str, Any]) -> str:
    """The format's sample, else the shortest string ``minLength`` allows. A ``pattern`` is not met."""
    name = schema.get("format")
    if isinstance(name, str) and name in STRICT_FORMATS:
        return STRICT_FORMATS[name]
    length = _number(schema, "minLength")
    return "x" * int(length) if length is not None and length <= _MAX_FILLER else ""


def _number(schema: dict[str, Any], keyword: str) -> Fraction | None:
    """A numeric keyword's exact value, read from its decimal digits so that 0.1 is a tenth."""
    value = schema.get(keyword)
    if not isinstance(value, int | float) or isinstance(value, bool) or not math.isfinite(value):
        return None
    return Fraction(repr(value))


def _limits(schema: dict[str, Any], inclusive: str, exclusive: str) -> list[tuple[Fraction, bool]]:
    """The limits the schema sets on one side, each with whether it is itself left out."""
    return [
        (value, left_out)
        for value, left_out in ((_number(schema, inclusive), False), (_number(schema, exclusive), True))
        if value is not None
    ]


def _number_instance(schema: dict[str, Any], *, whole: bool) -> int | float:
    """The lowest number the schema allows or, with no lower limit, the highest up to 0."""
    low = max(_limits(schema, "minimum", "exclusiveMinimum"), default=None)
    high = min(_limits(schema, "maximum", "exclusiveMaximum"), key=lambda limit: (limit[0], not limit[1]), default=None)
    step = _number(schema, "multipleOf")
    if step is not None and step > 0:
        # The whole multiples of p/q are the multiples of p.
        unit = Fraction(step.numerator) if whole else step
    else:
        unit = Fraction(1) if whole else None
    if low is not None:
        limit, left_out = low
        if unit is not None:
            found = math.ceil(limit / unit) * unit
            found += unit if left_out and found == limit else 0
        elif left_out:
            # Halfway to the upper limit when a step of one would reach it.
            found = limit + 1 if high is None or limit + 1 < high[0] else (limit + high[0]) / 2
        else:
            found = limit
    elif high is None:
        return 0
    else:
        limit, left_out = high
        if unit is not None:
            found = math.floor(limit / unit) * unit
            found -= unit if left_out and found == limit else 0
        else:
            found = limit - left_out
        found = min(Fraction(0), found)
    return int(found) if found.denominator == 1 else float(found)


def _dump(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"))


def structured_text(response_format: dict[str, Any] | None, *, model: str, prompt: str) -> str | None:
    """The completion text for a ``json_object`` or ``json_schema`` format; None for plain text.

    ``response_format`` is the normalised form: ``{"type", "schema"?}``.
    """
    if response_format is None or response_format["type"] == "text":
        return None
    if response_format["type"] == "json_object":
        return _dump({"simulated": True, "model": model, "prompt": prompt})
    return _dump(schema_instance(response_format.get("schema") or {}))


def _json_number(digits: str) -> float:
    value = float(digits)
    if not math.isfinite(value):
        raise ValueError  # not a number JSON can hold
    return value


# Reads a trigger's arguments, and refuses what ``arguments`` could not carry: NaN, Infinity, 1e999.
_ARGUMENTS = json.JSONDecoder(parse_constant=_json_number, parse_float=_json_number)


def _trigger(content: str) -> tuple[str, dict[str, Any] | None] | None:
    """The first tool trigger in ``content``: the tool's name and the arguments it gives, if it gives any.

    ``[simulate:tool_call=name]`` gives none, and ``[simulate:tool_call=name:{...}]``
    gives the one JSON object after the colon. Braces that are not such an
    object, or are not closed by ``]``, still make a trigger while a ``}]``
    comes later in the message, and give no arguments.
    """
    last_close = content.rfind("}]")
    for head in _TOOL_TRIGGER_RE.finditer(content):
        end = head.end()
        if content.startswith("]", end):
            return head.group(1), None
        if not content.startswith(":{", end) or end not in range(last_close):
            # No "}]" is left to close any arguments, here or after here.
            continue
        try:
            # The text starts with a brace, so what parses is an object.
            arguments, stop = _ARGUMENTS.raw_decode(content, end + 1)
        except (ValueError, RecursionError):
            return head.group(1), None
        return head.group(1), arguments if content.startswith("]", stop) else None
    return None


def decide_tool_call(
    tools: list[FunctionTool],
    mode: str,
    forced: str | None,
    messages: list[dict[str, Any]],
    *,
    triggers: bool,
) -> ToolCall | None:
    """The call this request makes certain, or None.

    ``mode`` is "none", "auto", "required" or "function"; ``forced`` names the
    declared tool a "function" choice picked.
    """
    if not tools or mode == "none":
        return None
    # Two tools of one name are the first of them, however it is chosen.
    by_name: dict[str, FunctionTool] = {}
    for declared in tools:
        by_name.setdefault(declared.name, declared)
    # A JSON object the trigger gave; None means "build them from the schema".
    arguments: dict[str, Any] | None = None
    if mode == "required":
        tool = tools[0]
    elif mode == "function" and forced is not None:
        tool = by_name[forced]
    else:
        last = messages[-1] if messages else {}
        content = last.get("content")
        if not triggers or last.get("role") != "user" or not isinstance(content, str):
            return None
        found = _trigger(content)
        if found is None or found[0] not in by_name:
            return None
        tool, arguments = by_name[found[0]], found[1]
    if arguments is None:
        instance = schema_instance(tool.parameters)
        arguments = instance if isinstance(instance, dict) else {}
    return ToolCall(call_id=f"call_{uuid.uuid4().hex[:24]}", name=tool.name, arguments=_dump(arguments))
