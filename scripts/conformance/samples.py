"""Values made from a contract's own schemas: one that fits a field, and one that does not."""

from __future__ import annotations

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
