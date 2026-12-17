"""What every inference wire format shares.

Reading a JSON body, the error shapes for a bad or unsupported parameter, the
response headers, the token note the rate limiter reads, and the request
fields chat completions and Responses both take (``tools``, a response
format, ``service_tier``). app/pipeline.py (chat completions, embeddings) and
app/responses.py build on it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app import engine, errors, json_body, tools
from app.content_safety import FilterOutcome
from app.state import AppState
from app.tools import FunctionTool

REGION_HEADER_VALUE = "local-simulator"

# request.state attribute a runner sets to the tokens its answer reports, for
# the deployment's rate limit (app/rate_limits.py). Unset means none.
TOKENS_USED = "foundry_tokens_used"
# request.state attribute set when the prompt filter refused the request, for
# the request log: Azure OpenAI's 400 for it carries no header that says so.
PROMPT_BLOCKED = "foundry_prompt_blocked"


def note_tokens(request: Request, payload: dict[str, Any], *, cached: bool = False) -> None:
    """Record what this answer costs: its reported total, or nothing for a semantic-cache hit."""
    setattr(request.state, TOKENS_USED, 0 if cached else int(payload["usage"]["total_tokens"]))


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
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_characters(item) for item in value)
    if isinstance(value, dict):
        return sum(_characters(value.get(field)) for field in ("content", "text", "output"))
    return 0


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
# A model route's answer to a caller it recognised had this too. Every recorded one said NOT_SET, because no
# recorded request sent the header; repeating a value that is sent is the simulator's reading of that word.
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


async def read_json_body(request: Request, *, model_inference: bool = False) -> dict[str, Any] | JSONResponse:
    try:
        body = await json_body.read(request)
    except Exception:
        if model_inference:
            return errors.model_inference_error(400, "invalid_request", "Request body must be valid JSON.")
        return errors.openai_error(400, "Request body must be valid JSON.")
    if not isinstance(body, dict):
        if model_inference:
            return errors.model_inference_error(400, "invalid_request", "Request body must be a JSON object.")
        return errors.openai_error(400, "Request body must be a JSON object.")
    return body


def validation_error(message: str, param: str, *, model_inference: bool) -> JSONResponse:
    if model_inference:
        return errors.model_inference_error(
            422,
            "invalid_parameter",
            "One of the parameters contain invalid values.",
            location=[param],
            input_value=message,
        )
    return errors.openai_error(400, message, param=param)


def unsupported_parameter(
    parameter: str,
    value: Any,
    *,
    model_inference: bool,
) -> JSONResponse:
    if model_inference:
        detail_input = value
        if parameter == "response_format" and isinstance(value, dict) and isinstance(value.get("type"), str):
            detail_input = value["type"]
        return errors.model_inference_error(
            422,
            "parameter_not_supported",
            "One of the parameters contain invalid values.",
            location=[parameter],
            input_value=detail_input,
        )
    return errors.openai_error(
        400,
        f"The parameter '{parameter}' is not supported by the simulator.",
        param=parameter,
        code="parameter_not_supported",
    )


ToolChoice = tuple[str, str | None]


def parse_tools(
    body: dict[str, Any], *, nested: bool, project: bool = False
) -> tuple[list[FunctionTool], ToolChoice] | JSONResponse:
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
            return validation_error("'tools' must be an array.", "tools", model_inference=False)
        for index, raw in enumerate(raw_tools):
            field = f"tools[{index}]"
            if not isinstance(raw, dict):
                return validation_error(f"'{field}' must be an object.", field, model_inference=False)
            if raw.get("type") != "function":
                # Hosted tools (file search, code interpreter, MCP, ...) need a runtime the simulator lacks.
                return errors.openai_error(
                    400,
                    "Only function tools are supported by the simulator.",
                    param=f"{field}.type",
                    code="parameter_not_supported",
                )
            function = raw.get("function") if nested else raw
            name = function.get("name") if isinstance(function, dict) else None
            if not isinstance(function, dict) or not isinstance(name, str) or not name:
                return validation_error(f"'{field}' needs a function name.", field, model_inference=False)
            parameters = function.get("parameters")
            if parameters is not None and not isinstance(parameters, dict):
                return validation_error(
                    f"'{field}' parameters must be a JSON Schema object.", field, model_inference=False
                )
            strict = _strict(function, f"{field}.function" if nested else field)
            if isinstance(strict, JSONResponse):
                return strict
            if parameters is not None:
                refused = _schema_refused(
                    parameters,
                    strict=strict,
                    subject=f"function '{name}'",
                    param=f"{field}.function.parameters" if nested else f"{field}.parameters",
                    code="invalid_function_parameters",
                    project=project,
                )
                if refused is not None:
                    return refused
            declared.append(FunctionTool(name=name, parameters=parameters))
    if "parallel_tool_calls" in body and not isinstance(body["parallel_tool_calls"], bool):
        return validation_error(
            "'parallel_tool_calls' must be a boolean.", "parallel_tool_calls", model_inference=False
        )
    choice = body.get("tool_choice")
    if choice is None:
        return declared, ("auto", None)
    if isinstance(choice, dict):
        named = choice.get("function") if nested else choice
        name = named.get("name") if isinstance(named, dict) else None
        if choice.get("type") != "function" or not isinstance(name, str):
            return validation_error(
                "'tool_choice' must be 'none', 'auto', 'required' or name a function.",
                "tool_choice",
                model_inference=False,
            )
        if name not in {tool.name for tool in declared}:
            return validation_error(
                f"'tool_choice' names '{name}', which is not in 'tools'.", "tool_choice", model_inference=False
            )
        return declared, ("function", name)
    if not isinstance(choice, str) or choice not in ("none", "auto", "required"):
        return validation_error(
            "'tool_choice' must be 'none', 'auto', 'required' or name a function.",
            "tool_choice",
            model_inference=False,
        )
    if choice != "none" and not declared:
        return validation_error("'tool_choice' needs 'tools'.", "tool_choice", model_inference=False)
    return declared, (choice, None)


def parse_format(raw: Any, field: str, *, nested: bool, project: bool = False) -> dict[str, Any] | None | JSONResponse:
    """Check a chat ``response_format`` or a Responses ``text.format``; return ``{"type", "schema"?}``.

    ``project`` is set on a project endpoint, which closes a strict schema's open objects instead of refusing them.
    """
    if raw is None:
        return None
    kind = raw.get("type") if isinstance(raw, dict) else None
    if not isinstance(kind, str) or kind not in ("text", "json_object", "json_schema"):
        return validation_error(
            f"'{field}.type' must be 'text', 'json_object' or 'json_schema'.", field, model_inference=False
        )
    if kind != "json_schema":
        return {"type": kind}
    described = raw.get("json_schema") if nested else raw
    if not isinstance(described, dict) or not isinstance(described.get("name"), str) or not described["name"]:
        return validation_error(f"'{field}' needs a schema name.", field, model_inference=False)
    schema = described.get("schema", {})
    if not isinstance(schema, dict):
        return validation_error(f"'{field}' schema must be a JSON Schema object.", field, model_inference=False)
    strict = _strict(described, f"{field}.json_schema" if nested else field)
    if isinstance(strict, JSONResponse):
        return strict
    if project and strict:
        schema = tools.closed_schema(schema, require_all=False)
    refused = _schema_refused(
        schema,
        strict=strict,
        # Live says response_format on both surfaces, and gives a code only on Responses.
        subject=f"response_format '{described['name']}'",
        param=field if nested else f"{field}.schema",
        code=None if nested else "invalid_json_schema",
        project=project,
    )
    if refused is not None:
        return refused
    # Only a strict format says so, which keeps a legacy format's cache key as it was.
    return {"type": kind, "schema": schema, "strict": True} if strict else {"type": kind, "schema": schema}


def _strict(described: dict[str, Any], field: str) -> bool | JSONResponse:
    """A schema's ``strict`` flag: absent or null is the legacy, unchecked mode."""
    strict = described.get("strict")
    if strict is not None and not isinstance(strict, bool):
        param = f"{field}.strict"
        return errors.openai_error(
            400,
            f"Invalid type for '{param}': expected a boolean, but got {json_kind(strict)} instead.",
            param=param,
            code="invalid_type",
        )
    return strict is True


def json_kind(value: Any) -> str:
    """A JSON value's type with its article, as an invalid_type message names it."""
    kinds = {str: "a string", int: "an integer", float: "a decimal", list: "an array", dict: "an object"}
    return {**kinds, bool: "a boolean", type(None): "null"}[type(value)]


def _schema_refused(
    schema: dict[str, Any], *, strict: bool, subject: str, param: str, code: str | None, project: bool = False
) -> JSONResponse | None:
    """The 400 for a schema a request may not carry (app/tools.py:check_schema), before anything is generated."""
    try:
        tools.check_schema(schema, strict=strict)
    except tools.SchemaProblem as problem:
        message = f"Invalid schema for {subject}: {problem}"
        if project and code is not None:
            return errors.surface_error(400, message, project=True, param=param, code=code)
        return errors.openai_error(400, message, param=param, code=code)
    return None


def parse_service_tier(body: dict[str, Any]) -> str | None | JSONResponse:
    tier = body.get("service_tier")
    if tier is None:
        return None
    if not isinstance(tier, str) or tier not in tools.SERVICE_TIERS:
        return validation_error(
            f"'service_tier' must be one of {', '.join(tools.SERVICE_TIERS)}.", "service_tier", model_inference=False
        )
    return tier


def parse_reasoning_effort(value: Any, field: str, *, chat: bool) -> str | None | JSONResponse:
    """Check a reasoning effort. Azure accepts ``max`` on the Responses API only."""
    if value is None:
        return None
    allowed = [effort for effort in engine.REASONING_TOKENS if not (chat and effort == "max")]
    if not isinstance(value, str) or value not in allowed:
        return validation_error(f"'{field}' must be one of {', '.join(allowed)}.", field, model_inference=False)
    return value


async def replay(chunks: list[str]) -> AsyncIterator[str]:
    """Send already-rendered SSE events, one write per event.

    Starlette runs a plain iterator in its thread pool, one hop per event;
    the events are already in memory, so an async generator sends the same
    bytes in the same writes without leaving the event loop.
    """
    for chunk in chunks:
        yield chunk


def prompt_blocked(
    request: Request,
    outcome: FilterOutcome,
    *,
    model_inference: bool = False,
    responses: bool = False,
) -> Response:
    if responses:
        response = errors.responses_content_filter_error(outcome.content_filter_result(include_jailbreak=True))
    else:
        response = errors.content_filter_error(
            outcome.content_filter_result(include_jailbreak=True),
            model_inference=model_inference,
        )
    setattr(request.state, PROMPT_BLOCKED, True)
    return response


def positive_integer(value: Any, field: str, *, model_inference: bool) -> int | JSONResponse | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return validation_error(f"'{field}' must be a positive integer.", field, model_inference=model_inference)
    return value


def non_negative_integer(value: Any, field: str, *, model_inference: bool) -> int | JSONResponse | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return validation_error(f"'{field}' must be a non-negative integer.", field, model_inference=model_inference)
    return value


def validate_range(
    value: Any, field: str, low: float, high: float, *, model_inference: bool
) -> float | JSONResponse | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= float(value) <= high:
        return validation_error(f"'{field}' must be between {low} and {high}.", field, model_inference=model_inference)
    return float(value)


def is_metadata(value: Any) -> bool:
    """True for the ``metadata`` every v1 resource takes: an object of string keys and values."""
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
