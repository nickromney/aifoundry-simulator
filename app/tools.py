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
(``json_schema``) is built from its schema the same way. Both are shapes for
a client to parse, not answers.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

_TOOL_TRIGGER_RE = re.compile(r"\[simulate:tool_call=([A-Za-z0-9_.-]+)(?::(\{.*\}))?\]", re.DOTALL)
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

    def chat_message_call(self) -> dict[str, Any]:
        return {"id": self.call_id, "type": "function", "function": {"name": self.name, "arguments": self.arguments}}


def served_tier(requested: str) -> str:
    """The tier a response reports: ``auto`` resolves to ``default``."""
    return "default" if requested == "auto" else requested


def _resolve_ref(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    ref = schema.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return schema
    node: Any = root
    for part in ref[2:].split("/"):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def schema_instance(schema: Any, root: Any = None, depth: int = 0) -> Any:  # noqa: C901 - one branch per JSON Schema keyword
    """The smallest JSON value that fits ``schema``, for the keywords clients commonly send."""
    if not isinstance(schema, dict) or depth > _MAX_SCHEMA_DEPTH:
        return None
    root = schema if root is None else root
    schema = _resolve_ref(schema, root)
    if "const" in schema:
        return schema["const"]
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    for keyword in ("anyOf", "oneOf", "allOf"):
        options = schema.get(keyword)
        if isinstance(options, list) and options:
            return schema_instance(options[0], root, depth + 1)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = kind[0] if kind else None
    if kind == "object" or (kind is None and isinstance(schema.get("properties"), dict)):
        properties = schema.get("properties")
        properties = properties if isinstance(properties, dict) else {}
        required = schema.get("required")
        names = [name for name in required if name in properties] if isinstance(required, list) else list(properties)
        return {name: schema_instance(properties[name], root, depth + 1) for name in names}
    if kind == "array":
        count = schema.get("minItems")
        count = count if isinstance(count, int) and not isinstance(count, bool) and 1 <= count <= 8 else 0
        return [schema_instance(schema.get("items"), root, depth + 1) for _ in range(count)]
    if kind == "string":
        return ""
    if kind in ("integer", "number"):
        minimum = schema.get("minimum")
        return minimum if isinstance(minimum, int | float) and not isinstance(minimum, bool) else 0
    if kind == "boolean":
        return False
    return None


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
    by_name = {tool.name: tool for tool in tools}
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
        match = _TOOL_TRIGGER_RE.search(content)
        if match is None or match.group(1) not in by_name:
            return None
        tool = by_name[match.group(1)]
        if match.group(2) is not None:
            try:
                # The pattern only takes text in braces, so what parses is an object.
                arguments = json.loads(match.group(2))
            except ValueError:
                pass
    if arguments is None:
        instance = schema_instance(tool.parameters)
        arguments = instance if isinstance(instance, dict) else {}
    return ToolCall(call_id=f"call_{uuid.uuid4().hex[:24]}", name=tool.name, arguments=_dump(arguments))
