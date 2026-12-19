"""What every inference wire format shares.

Reading a JSON body, the checks on a parameter's value, the response headers,
what a runner answers with, and the request fields chat completions and
Responses both take (``tools``, a response format, ``service_tier``). A
check raises what it refuses (app/refusals.py). app/pipeline.py (chat completions, embeddings) and
app/responses.py build on it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from app import engine, errors, json_body, refusals, tools
from app.refusals import Publisher
from app.state import AppState
from app.tools import FunctionTool

REGION_HEADER_VALUE = "local-simulator"


@dataclass(frozen=True)
class Answer:
    """A reply to one inference request, with what the rate limiter and the request log need to know about it."""

    response: Response
    # What it cost: the total it reports, or nothing for a refusal or a semantic-cache hit.
    tokens: int = 0
    # Whether the prompt filter refused the request.
    blocked: bool = False
    # "hit" or "miss" when the semantic cache took part.
    cache: str | None = None
    streamed: bool = False
    # Whether an operator's fault rule sent it.
    injected: bool = False


# What a live chat request was charged on top of a quarter of its text. Live charged the prompt's own token
# count; these are fitted to the replies recorded on 11 and 15 December 2026 and come within 8 of each.
CHAT_TOKENS = 4
MESSAGE_TOKENS = 4
TOOLS_TOKENS = 110
# A quarter of a schema's JSON, less this.
SCHEMA_DISCOUNT = 28


def _chat_overhead(body: dict[str, Any]) -> int:
    messages, described = body.get("messages"), body.get("response_format")
    found = CHAT_TOKENS + MESSAGE_TOKENS * (len(messages) if isinstance(messages, list) else 0)
    if body.get("tools"):
        found += TOOLS_TOKENS
    if isinstance(described, dict) and described.get("type") == "json_schema":
        found += max(0, len(json.dumps(described, separators=(",", ":"))) // 4 - SCHEMA_DISCOUNT)
    return found


def _characters(value: Any) -> int:
    """The characters of prompt text in a request field: strings, lists of them, and messages' or parts' text."""
    # Not recursive: a body may nest deeper than Python's stack goes.
    found, waiting = 0, [value]
    while waiting:
        value = waiting.pop()
        if isinstance(value, str):
            found += len(value)
        elif isinstance(value, list):
            waiting.extend(value)
        elif isinstance(value, dict):
            waiting.extend(value.get(field) for field in ("content", "text", "output"))
    return found


def _earlier_characters(state: AppState, body: dict[str, Any]) -> int:
    """The characters of the turns a Responses request continues from, its answers included."""
    previous, conversation = body.get("previous_response_id"), body.get("conversation")
    context = None
    if isinstance(previous, str):
        stored = state.responses.get(previous)
        context = stored.context if stored is not None else None
    elif conversation is not None:
        named = conversation.get("id") if isinstance(conversation, dict) else conversation
        context = state.conversations.context(named) if isinstance(named, str) else None
    return 0 if context is None else _characters(context.messages())


async def arrival_tokens(request: Request, state: AppState) -> int:
    """Azure's estimate of a request's tokens when it arrives, which is what its rate limit is charged.

    Responses and embeddings were charged a quarter of the prompt's
    characters, rounded down, and nothing for tools, a schema, the output
    limit or the answer. Chat was charged for its messages, tools and schema
    too (``_chat_overhead``). A response that continues another was charged
    for every turn before it (15 December 2026: 975 tokens, then 979); a
    conversation is taken to be charged alike. A body that cannot be read is charged nothing;
    its runner refuses it.
    """
    try:
        body = await json_body.read(request)
    except Exception:
        return 0
    if not isinstance(body, dict):
        return 0
    characters = sum(_characters(body.get(field)) for field in ("input", "messages", "instructions"))
    characters += _earlier_characters(state, body)
    return characters // 4 + (_chat_overhead(body) if "messages" in body else 0)


# Every recorded reply had an ``apim-request-id`` of its own, whatever its status and route (app/main.py sends it).
SERVICE_REQUEST_ID = "apim-request-id"
# A model route's answer to a caller it recognised had this too: the value the request sent, or NOT_SET.
CLIENT_REQUEST_ID = "x-ms-client-request-id"
NOT_SET = "Not-Set"


def name_service(response: Response, *, numbered: bool = True) -> Response:
    """``response`` with the service's own ``x-ms-region`` and ``x-request-id``, where the recordings had them.

    Every reply had both but these: a refused credential and a path the account
    does not have had neither, and the refusals app/errors.py builds as
    ``Unnumbered`` had only the region. So had every Content Safety and Language
    reply, whose routes pass ``numbered=False``.
    """
    if response.status_code == 401 or isinstance(response, errors.Unserved):
        return response
    response.headers["x-ms-region"] = REGION_HEADER_VALUE
    if numbered and not isinstance(response, errors.Unnumbered):
        response.headers["x-request-id"] = str(uuid.uuid4())
    return response


async def read_json_body(request: Request) -> dict[str, Any]:
    try:
        body = await json_body.read(request)
    except Exception as problem:
        raise refusals.unreadable(problem) from None
    if not isinstance(body, dict):
        raise refusals.not_an_object(body)
    return body


ToolChoice = tuple[str, str | None]


def parse_tools(body: dict[str, Any], *, nested: bool) -> tuple[list[FunctionTool], ToolChoice]:
    """Check ``tools``, ``tool_choice`` and ``parallel_tool_calls``; return the tools and the choice.

    ``nested`` is chat completions' shape, ``{"type": "function", "function": {...}}``;
    Responses puts the function's fields beside ``type``. The choice comes back
    as (mode, name): mode is "none", "auto", "required" or "function", and only
    "function" has a name, a declared tool's.
    """
    raw_tools = body.get("tools")
    declared: list[FunctionTool] = []
    if raw_tools is not None:
        if not isinstance(raw_tools, list):
            raise refusals.invalid("'tools' must be an array.", "tools")
        for index, raw in enumerate(raw_tools):
            field = f"tools[{index}]"
            if not isinstance(raw, dict):
                raise refusals.invalid(f"'{field}' must be an object.", field)
            if raw.get("type") != "function":
                # Hosted tools (file search, code interpreter, MCP, ...) need a runtime the simulator lacks.
                raise refusals.own_words(
                    "Only function tools are supported by the simulator.",
                    param=f"{field}.type",
                    code="parameter_not_supported",
                )
            function = raw.get("function") if nested else raw
            name = function.get("name") if isinstance(function, dict) else None
            if not isinstance(function, dict) or not isinstance(name, str) or not name:
                raise refusals.invalid(f"'{field}' needs a function name.", field)
            parameters = function.get("parameters")
            if parameters is not None and not isinstance(parameters, dict):
                raise refusals.invalid(f"'{field}' parameters must be a JSON Schema object.", field)
            strict = _strict(function, f"{field}.function" if nested else field)
            if parameters is not None:
                _check_schema(
                    parameters,
                    strict=strict,
                    subject=f"function '{name}'",
                    param=f"{field}.function.parameters" if nested else f"{field}.parameters",
                    code="invalid_function_parameters",
                )
            declared.append(FunctionTool(name=name, parameters=parameters))
    if "parallel_tool_calls" in body and not isinstance(body["parallel_tool_calls"], bool):
        raise refusals.wrong_type("parallel_tool_calls", body["parallel_tool_calls"], "boolean")
    choice = body.get("tool_choice")
    if choice is None:
        return declared, ("auto", None)
    if isinstance(choice, dict):
        named = choice.get("function") if nested else choice
        name = named.get("name") if isinstance(named, dict) else None
        if choice.get("type") != "function" or not isinstance(name, str):
            raise refusals.invalid(
                "'tool_choice' must be 'none', 'auto', 'required' or name a function.", "tool_choice"
            )
        if name not in {tool.name for tool in declared}:
            raise refusals.invalid(f"'tool_choice' names '{name}', which is not in 'tools'.", "tool_choice")
        return declared, ("function", name)
    if not isinstance(choice, str) or choice not in ("none", "auto", "required"):
        raise refusals.invalid("'tool_choice' must be 'none', 'auto', 'required' or name a function.", "tool_choice")
    if choice != "none" and not declared:
        raise refusals.invalid("'tool_choice' needs 'tools'.", "tool_choice")
    return declared, (choice, None)


def parse_format(raw: Any, field: str, *, nested: bool, project: bool = False) -> dict[str, Any] | None:
    """Check a chat ``response_format`` or a Responses ``text.format``; return ``{"type", "schema"?}``.

    ``project`` is set on a project endpoint, which closes a strict schema's open objects instead of refusing them.
    """
    if raw is None:
        return None
    kind = raw.get("type") if isinstance(raw, dict) else None
    if not isinstance(kind, str) or kind not in ("text", "json_object", "json_schema"):
        raise refusals.invalid(f"'{field}.type' must be 'text', 'json_object' or 'json_schema'.", field)
    if kind != "json_schema":
        return {"type": kind}
    described = raw.get("json_schema") if nested else raw
    if not isinstance(described, dict) or not isinstance(described.get("name"), str) or not described["name"]:
        raise refusals.invalid(f"'{field}' needs a schema name.", field)
    schema = described.get("schema", {})
    if not isinstance(schema, dict):
        raise refusals.invalid(f"'{field}' schema must be a JSON Schema object.", field)
    strict = _strict(described, f"{field}.json_schema" if nested else field)
    if project and strict:
        schema = tools.closed_schema(schema, require_all=False)
    _check_schema(
        schema,
        strict=strict,
        # Live says response_format for both operations, and gives a code only on Responses.
        subject=f"response_format '{described['name']}'",
        param=field if nested else f"{field}.schema",
        code=None if nested else "invalid_json_schema",
    )
    # Only a strict format says so, which keeps a legacy format's cache key as it was.
    return {"type": kind, "schema": schema, "strict": True} if strict else {"type": kind, "schema": schema}


def _strict(described: dict[str, Any], field: str) -> bool:
    """A schema's ``strict`` flag: absent or null is the legacy, unchecked mode."""
    strict = described.get("strict")
    if strict is not None and not isinstance(strict, bool):
        raise refusals.wrong_strict(f"{field}.strict", strict)
    return strict is True


def _check_schema(schema: dict[str, Any], *, strict: bool, subject: str, param: str, code: str | None) -> None:
    """Refuse a schema a request may not carry (app/tools.py:check_schema), before anything is generated."""
    try:
        tools.check_schema(schema, strict=strict)
    except tools.SchemaProblem as problem:
        raise refusals.azure_words(f"Invalid schema for {subject}: {problem}", param=param, code=code) from None


# As Responses lists them. The simulator does not serve "fast".
LIVE_SERVICE_TIERS = ("auto", "default", "fast", "flex", "priority")


def parse_service_tier(body: dict[str, Any], *, chat: bool, openai: bool = True) -> str | None:
    """The tier a request asks for. ``openai`` is unset for a chat model that is not Azure OpenAI's."""
    tier = body.get("service_tier")
    if tier is None:
        return None
    if not isinstance(tier, str) or tier not in tools.SERVICE_TIERS:
        if tier == "fast":
            raise refusals.unsupported("service_tier", tier)
        if not chat:
            raise refusals.invalid_service_tier(tier, LIVE_SERVICE_TIERS)
        if openai and isinstance(tier, str):
            raise refusals.invalid_value(tier, LIVE_SERVICE_TIERS, "service_tier")
        # Not recorded.
        raise refusals.invalid(f"'service_tier' must be one of {', '.join(tools.SERVICE_TIERS)}.", "service_tier")
    return tier


def parse_reasoning_effort(value: Any, field: str, *, chat: bool) -> str | None:
    """Check a reasoning effort. Azure accepts ``max`` on the Responses API only."""
    if value is None:
        return None
    allowed = [effort for effort in engine.REASONING_TOKENS if not (chat and effort == "max")]
    if not isinstance(value, str) or value not in allowed:
        raise refusals.invalid(f"'{field}' must be one of {', '.join(allowed)}.", field)
    return value


class RenderedStream(Response):
    """Send already-rendered SSE events, one write per event.

    Under uvicorn's ASGI spec 2.3, Starlette's ``StreamingResponse`` runs a
    stream in a task group beside a task that waits for the client to go.
    Every event here is in memory before the response exists, so a write
    waits only on uvicorn's flow control, which a disconnect releases, and
    uvicorn drops what is sent after one: watching for it stopped nothing
    (the remaining writes ran before the watcher woke) and cost a task group
    and two loop turns per stream. The start message (the same headers, no
    ``content-length``) and the body messages are the ones
    ``StreamingResponse`` sent (tests/test_rendered_stream.py).
    """

    media_type = "text/event-stream"

    def __init__(self, chunks: list[str], headers: Mapping[str, str] | None = None) -> None:
        self.chunks = chunks
        self.status_code = 200
        self.background = None
        self.init_headers(headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        for chunk in self.chunks:
            await send({"type": "http.response.body", "body": chunk.encode(self.charset), "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})


def positive_integer(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise refusals.invalid(f"'{field}' must be a positive integer.", field)
    return value


def non_negative_integer(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise refusals.invalid(f"'{field}' must be a non-negative integer.", field)
    return value


def validate_range(
    value: Any, field: str, low: float, high: float, *, publisher: Publisher = Publisher.AZURE_OPENAI
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise refusals.invalid(f"'{field}' must be between {low} and {high}.", field)
    if not low <= value <= high:
        raise refusals.out_of_range(field, value, low, high, publisher=publisher)
    return float(value)


def is_metadata(value: Any) -> bool:
    """True for the ``metadata`` every v1 resource takes: an object of string keys and values."""
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
