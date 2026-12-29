"""Values made from a contract's own schemas: one that fits a field, one that does not, and every one of an enum."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from scripts.conformance.contract import Contract, Schema

_PLAIN = {"string": "demo", "integer": 1, "number": 1, "boolean": True, "null": None}
_WRONG: tuple[Any, ...] = ({"not": "documented"}, "not-documented", -1.5, True, [{"not": "documented"}])


def fitting(contract: Contract, schema: Schema) -> Any:
    """The smallest value ``schema`` takes. The caller checks that it fits: some schemas need one written by hand."""
    node = contract.resolve(schema)
    for keyword in ("anyOf", "oneOf", "allOf"):
        if keyword in node:
            return next(made for part in node[keyword] if (made := fitting(contract, part)) is not None)
    if "enum" in node:
        return node["enum"][0]
    kind = node.get("type")
    if kind == "array":
        return [fitting(contract, node["items"])]
    if kind == "object":
        properties = node.get("properties", {})
        return {name: fitting(contract, properties[name]) for name in node.get("required", [])}
    return max(1, node.get("minimum", 1)) if kind in ("integer", "number") else _PLAIN.get(kind)


def unfitting(contract: Contract, schema: Schema) -> Any:
    """A value ``schema`` refuses, or None when it takes anything."""
    return next((value for value in _WRONG if contract.problems(schema, value, sent=True)), None)


def _enum(contract: Contract, schema: Schema) -> list[Any]:
    node = contract.resolve(schema)
    parts = [part for keyword in ("anyOf", "oneOf", "allOf") for part in node.get(keyword, [])]
    return [*node.get("enum", []), *(value for part in parts for value in _enum(contract, part))]


def _items(contract: Contract, schema: Schema) -> Schema | None:
    node = contract.resolve(schema)
    parts = [part for keyword in ("anyOf", "oneOf", "allOf") for part in node.get(keyword, [])]
    return node.get("items") or next((found for part in parts if (found := _items(contract, part))), None)


def variants(contract: Contract, schema: Schema, value: Any) -> Iterator[tuple[str, Any]]:
    """``value`` with one enum in it, at any depth, given each other documented value in turn, and what was changed.
    The caller leaves out those that are only valid beside something else."""
    yield from ((f"'{other}'", other) for other in _enum(contract, schema) if other != value)
    if isinstance(value, list) and value and (items := _items(contract, schema)):
        yield from ((what, [changed, *value[1:]]) for what, changed in variants(contract, items, value[0]))
    if isinstance(value, dict):
        for name, part in sorted(contract.properties(schema).items()):
            for what, changed in variants(contract, part, value.get(name)):
                yield f"{name} {what}", {**value, name: changed}
