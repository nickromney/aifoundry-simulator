"""Inference request pipeline.

Authentication happens in the router. This module validates each wire
format's request body and renders its response. The order between those two
steps (prompt filter, semantic cache, simulated latency, engine, output
filter, cache store) is shared by chat completions and Responses and lives in
``app/generation.py``; each format plugs in as a ``WireFormat``.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from app import engine, errors, tools
from app.config import Deployment
from app.content_safety import FilterOutcome
from app.generation import generate, latency_ms
from app.state import AppState
from app.tools import FunctionTool, ToolCall

REGION_HEADER_VALUE = "local-simulator"

_MESSAGE_ROLES = {"assistant", "developer", "system", "tool", "user"}
_MODEL_INFERENCE_EXTRA_PARAMETERS = {"error", "drop", "pass-through"}
_MODEL_INFERENCE_CHAT_FIELDS = {
    "frequency_penalty",
    "max_tokens",
    "messages",
    "model",
    "presence_penalty",
    "seed",
    "stop",
    "stream",
    "temperature",
    "top_p",
}
_MODEL_INFERENCE_EMBEDDING_FIELDS = {"dimensions", "encoding_format", "input", "input_type", "model"}
_UNSUPPORTED_CHAT_FIELDS = {
    "audio",
    "function_call",
    "functions",
    "logprobs",
    "modalities",
    "prediction",
}
_UNSUPPORTED_RESPONSE_FIELDS = {
    "background",
    "include",
    "prompt",
    "reasoning",
}


# request.state attribute a runner sets to the tokens its answer reports, for
# the deployment's rate limit (app/rate_limits.py). Unset means none.
TOKENS_USED = "foundry_tokens_used"


def _note_tokens(request: Request, payload: dict[str, Any], *, cached: bool = False) -> None:
    """Record what this answer costs: its reported total, or nothing for a semantic-cache hit."""
    setattr(request.state, TOKENS_USED, 0 if cached else int(payload["usage"]["total_tokens"]))


def _base_headers() -> dict[str, str]:
    return {"x-request-id": uuid.uuid4().hex, "x-ms-region": REGION_HEADER_VALUE}


async def _read_json_body(request: Request, *, model_inference: bool = False) -> dict[str, Any] | JSONResponse:
    try:
        body = await request.json()
    except Exception:
        if model_inference:
            return errors.model_inference_error(400, "invalid_request", "Request body must be valid JSON.")
        return errors.openai_error(400, "Request body must be valid JSON.")
    if not isinstance(body, dict):
        if model_inference:
            return errors.model_inference_error(400, "invalid_request", "Request body must be a JSON object.")
        return errors.openai_error(400, "Request body must be a JSON object.")
    return body


def _validation_error(message: str, param: str, *, model_inference: bool) -> JSONResponse:
    if model_inference:
        return errors.model_inference_error(
            422,
            "invalid_parameter",
            "One of the parameters contain invalid values.",
            location=[param],
            input_value=message,
        )
    return errors.openai_error(400, message, param=param)


def _unsupported_parameter(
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


def _prepare_model_inference_body(
    body: dict[str, Any], supported: set[str], extra_parameters: str
) -> dict[str, Any] | JSONResponse:
    """Apply the documented ``extra-parameters`` policy before validation."""
    if extra_parameters not in _MODEL_INFERENCE_EXTRA_PARAMETERS:
        return _validation_error(
            "'extra-parameters' must be 'error', 'drop', or 'pass-through'.",
            "extra-parameters",
            model_inference=True,
        )
    if "extra-parameters" in body:
        return _unsupported_parameter("extra-parameters", body["extra-parameters"], model_inference=True)
    unsupported = [key for key in body if key != "extra-parameters" and key not in supported]
    if extra_parameters == "drop":
        return {key: value for key, value in body.items() if key not in unsupported}
    if unsupported:
        if extra_parameters == "pass-through":
            return _unsupported_parameter("extra-parameters", extra_parameters, model_inference=True)
        return _unsupported_parameter(unsupported[0], body[unsupported[0]], model_inference=True)
    return {key: value for key, value in body.items() if key != "extra-parameters"}


def _message_text(message: dict[str, Any], *, field: str = "messages") -> str | JSONResponse:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        return _validation_error(
            f"'{field}' content must be a string or non-empty array.", field, model_inference=False
        )
    parts: list[str] = []
    for index, part in enumerate(content):
        if not isinstance(part, dict) or part.get("type") != "text":
            return _validation_error(
                f"Only text content is supported in {field}[{index}].",
                field,
                model_inference=False,
            )
        text = part.get("text")
        if not isinstance(text, str):
            return _validation_error(
                f"{field}[{index}].text must be a string.",
                field,
                model_inference=False,
            )
        parts.append(text)
    return "".join(parts)


def _valid_tool_calls(calls: Any) -> bool:
    if not isinstance(calls, list) or not calls:
        return False
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if (
            not isinstance(call, dict)
            or not isinstance(call.get("id"), str)
            or call.get("type", "function") != "function"
            or not isinstance(function, dict)
            or not isinstance(function.get("name"), str)
            or not isinstance(function.get("arguments"), str)
        ):
            return False
    return True


ToolChoice = tuple[str, str | None]


def _parse_tools(body: dict[str, Any], *, nested: bool) -> tuple[list[FunctionTool], ToolChoice] | JSONResponse:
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
            return _validation_error("'tools' must be an array.", "tools", model_inference=False)
        for index, raw in enumerate(raw_tools):
            field = f"tools[{index}]"
            if not isinstance(raw, dict):
                return _validation_error(f"'{field}' must be an object.", field, model_inference=False)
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
                return _validation_error(f"'{field}' needs a function name.", field, model_inference=False)
            parameters = function.get("parameters")
            if parameters is not None and not isinstance(parameters, dict):
                return _validation_error(
                    f"'{field}' parameters must be a JSON Schema object.", field, model_inference=False
                )
            declared.append(FunctionTool(name=name, parameters=parameters))
    if "parallel_tool_calls" in body and not isinstance(body["parallel_tool_calls"], bool):
        return _validation_error(
            "'parallel_tool_calls' must be a boolean.", "parallel_tool_calls", model_inference=False
        )
    choice = body.get("tool_choice")
    if choice is None:
        return declared, ("auto", None)
    if isinstance(choice, dict):
        named = choice.get("function") if nested else choice
        name = named.get("name") if isinstance(named, dict) else None
        if choice.get("type") != "function" or not isinstance(name, str):
            return _validation_error(
                "'tool_choice' must be 'none', 'auto', 'required' or name a function.",
                "tool_choice",
                model_inference=False,
            )
        if name not in {tool.name for tool in declared}:
            return _validation_error(
                f"'tool_choice' names '{name}', which is not in 'tools'.", "tool_choice", model_inference=False
            )
        return declared, ("function", name)
    if not isinstance(choice, str) or choice not in ("none", "auto", "required"):
        return _validation_error(
            "'tool_choice' must be 'none', 'auto', 'required' or name a function.",
            "tool_choice",
            model_inference=False,
        )
    if choice != "none" and not declared:
        return _validation_error("'tool_choice' needs 'tools'.", "tool_choice", model_inference=False)
    return declared, (choice, None)


def _parse_format(raw: Any, field: str, *, nested: bool) -> dict[str, Any] | None | JSONResponse:
    """Check a chat ``response_format`` or a Responses ``text.format``; return ``{"type", "schema"?}``."""
    if raw is None:
        return None
    kind = raw.get("type") if isinstance(raw, dict) else None
    if not isinstance(kind, str) or kind not in ("text", "json_object", "json_schema"):
        return _validation_error(
            f"'{field}.type' must be 'text', 'json_object' or 'json_schema'.", field, model_inference=False
        )
    if kind != "json_schema":
        return {"type": kind}
    described = raw.get("json_schema") if nested else raw
    if not isinstance(described, dict) or not isinstance(described.get("name"), str) or not described["name"]:
        return _validation_error(f"'{field}' needs a schema name.", field, model_inference=False)
    schema = described.get("schema", {})
    if not isinstance(schema, dict):
        return _validation_error(f"'{field}' schema must be a JSON Schema object.", field, model_inference=False)
    return {"type": kind, "schema": schema}


def _parse_service_tier(body: dict[str, Any]) -> str | None | JSONResponse:
    tier = body.get("service_tier")
    if tier is None:
        return None
    if not isinstance(tier, str) or tier not in tools.SERVICE_TIERS:
        return _validation_error(
            f"'service_tier' must be one of {', '.join(tools.SERVICE_TIERS)}.", "service_tier", model_inference=False
        )
    return tier


def _validate_messages(
    messages: Any, *, model_inference: bool
) -> tuple[list[dict[str, Any]], list[str]] | JSONResponse:
    if not isinstance(messages, list) or not messages:
        return _validation_error(
            "'messages' is required and must be a non-empty array.", "messages", model_inference=model_inference
        )
    validated: list[dict[str, Any]] = []
    text_values: list[str] = []
    for index, message in enumerate(messages):
        field = f"messages.{index}"
        if not isinstance(message, dict):
            return _validation_error(f"{field} must be an object.", field, model_inference=model_inference)
        role = message.get("role")
        if not isinstance(role, str) or role not in _MESSAGE_ROLES:
            return _validation_error(
                f"{field}.role must be one of {sorted(_MESSAGE_ROLES)}.",
                f"{field}.role",
                model_inference=model_inference,
            )
        if model_inference and role == "tool":
            return _unsupported_parameter("messages.role", role, model_inference=True)
        if model_inference and "tool_calls" in message:
            return _unsupported_parameter("messages.tool_calls", message["tool_calls"], model_inference=True)
        if role == "tool" and (not isinstance(message.get("tool_call_id"), str) or not message["tool_call_id"]):
            return _validation_error(
                f"{field}.tool_call_id is required for a tool message.", f"{field}.tool_call_id", model_inference=False
            )
        if "tool_calls" in message:
            if role != "assistant" or not _valid_tool_calls(message["tool_calls"]):
                return _validation_error(
                    f"{field}.tool_calls must be a non-empty array of function calls on an assistant message.",
                    f"{field}.tool_calls",
                    model_inference=False,
                )
            if message.get("content") is None:
                # An assistant turn that only called a tool has no text.
                validated.append(message)
                text_values.append("")
                continue
        text = _message_text(message, field=field)
        if isinstance(text, JSONResponse):
            if model_inference:
                return _unsupported_parameter(field, message.get("content"), model_inference=True)
            return text
        validated.append(message)
        text_values.append(text)
    return validated, text_values


def _positive_integer(value: Any, field: str, *, model_inference: bool) -> int | JSONResponse | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return _validation_error(f"'{field}' must be a positive integer.", field, model_inference=model_inference)
    return value


def _non_negative_integer(value: Any, field: str, *, model_inference: bool) -> int | JSONResponse | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return _validation_error(f"'{field}' must be a non-negative integer.", field, model_inference=model_inference)
    return value


def _validate_range(
    value: Any, field: str, low: float, high: float, *, model_inference: bool
) -> float | JSONResponse | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= float(value) <= high:
        return _validation_error(f"'{field}' must be between {low} and {high}.", field, model_inference=model_inference)
    return float(value)


def _validate_chat_body(
    body: dict[str, Any], *, model_inference: bool, extra_parameters: str = "error"
) -> tuple[dict[str, Any], list[dict[str, Any]]] | JSONResponse:
    supported = (
        _MODEL_INFERENCE_CHAT_FIELDS
        if model_inference
        else {
            "messages",
            "max_completion_tokens",
            "max_tokens",
            "model",
            "n",
            "parallel_tool_calls",
            "presence_penalty",
            "frequency_penalty",
            "response_format",
            "seed",
            "service_tier",
            "stop",
            "stream",
            "stream_options",
            "temperature",
            "tool_choice",
            "tools",
            "top_p",
            "user",
        }
    )
    if model_inference:
        prepared = _prepare_model_inference_body(body, supported, extra_parameters)
        if isinstance(prepared, JSONResponse):
            return prepared
        body = prepared
    for field in body:
        if field in _UNSUPPORTED_CHAT_FIELDS:
            return _unsupported_parameter(field, body[field], model_inference=model_inference)
        if field not in supported:
            return _unsupported_parameter(field, body[field], model_inference=model_inference)
    messages_result = _validate_messages(body.get("messages"), model_inference=model_inference)
    if isinstance(messages_result, JSONResponse):
        return messages_result
    messages, _ = messages_result
    max_tokens = body.get("max_tokens")
    max_completion_tokens = body.get("max_completion_tokens")
    if max_tokens is not None and max_completion_tokens is not None:
        return _validation_error(
            "Only one of 'max_tokens' or 'max_completion_tokens' may be provided.",
            "max_tokens",
            model_inference=model_inference,
        )
    for field in ("max_tokens", "max_completion_tokens"):
        validator = _non_negative_integer if model_inference else _positive_integer
        value = validator(body.get(field), field, model_inference=model_inference)
        if isinstance(value, JSONResponse):
            return value
    n = body.get("n", 1)
    if isinstance(n, bool) or not isinstance(n, int) or n != 1:
        return _unsupported_parameter("n", n, model_inference=model_inference)
    for field in ("temperature", "top_p"):
        high = 1.0 if field == "temperature" and model_inference else (2.0 if field == "temperature" else 1.0)
        low = 0.0
        value = _validate_range(body.get(field), field, low, high, model_inference=model_inference)
        if isinstance(value, JSONResponse):
            return value
    for field in ("presence_penalty", "frequency_penalty"):
        value = _validate_range(body.get(field), field, -2.0, 2.0, model_inference=model_inference)
        if isinstance(value, JSONResponse):
            return value
    if "seed" in body and (isinstance(body["seed"], bool) or not isinstance(body["seed"], int)):
        return _validation_error("'seed' must be an integer.", "seed", model_inference=model_inference)
    if "user" in body and not isinstance(body["user"], str):
        return _validation_error("'user' must be a string.", "user", model_inference=model_inference)
    stop = body.get("stop")
    if stop is not None and not (
        (isinstance(stop, str) and bool(stop))
        or (
            isinstance(stop, list)
            and 1 <= len(stop) <= 4
            and all(isinstance(item, str) and bool(item) for item in stop)
        )
    ):
        return _validation_error(
            "'stop' must be a string or an array of up to four strings.", "stop", model_inference=model_inference
        )
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        return _validation_error("'stream' must be a boolean.", "stream", model_inference=model_inference)
    stream_options = body.get("stream_options")
    if stream_options is not None:
        if not isinstance(stream_options, dict) or set(stream_options) - {"include_usage"}:
            return _validation_error(
                "'stream_options' only supports 'include_usage'.", "stream_options", model_inference=model_inference
            )
        if not isinstance(stream_options.get("include_usage"), bool):
            return _validation_error(
                "'stream_options.include_usage' must be a boolean.", "stream_options", model_inference=model_inference
            )
        if not stream:
            return _validation_error(
                "'stream_options' requires 'stream': true.", "stream_options", model_inference=model_inference
            )
    return body, messages


def _wants_stream_usage(body: dict[str, Any]) -> bool:
    stream_options = body.get("stream_options")
    return isinstance(stream_options, dict) and stream_options.get("include_usage") is True


def _cache_options(max_tokens: int | None, stop: str | list[str] | None, **more: Any) -> str:
    """The request options that change the answer; ``more`` adds only the ones that are set."""
    options = {"max_tokens": max_tokens, "stop": stop, **{key: value for key, value in more.items() if value}}
    return json.dumps(options, sort_keys=True, separators=(",", ":"))


async def _replay(chunks: list[str]) -> AsyncIterator[str]:
    """Send already-rendered SSE events, one write per event.

    Starlette runs a plain iterator in its thread pool, one hop per event;
    the events are already in memory, so an async generator sends the same
    bytes in the same writes without leaving the event loop.
    """
    for chunk in chunks:
        yield chunk


def _respond(payload: dict[str, Any], *, stream: bool, include_usage: bool, headers: dict[str, str]) -> Response:
    if stream:
        return StreamingResponse(
            _replay(engine.sse_chunks(payload, include_usage=include_usage)),
            media_type="text/event-stream",
            headers=headers,
        )
    return JSONResponse(content=payload, headers=headers)


def _prompt_blocked(
    outcome: FilterOutcome,
    headers: dict[str, str],
    *,
    model_inference: bool = False,
    responses: bool = False,
) -> Response:
    if responses:
        response = errors.responses_content_filter_error()
    else:
        response = errors.content_filter_error(
            outcome.content_filter_result(include_jailbreak=True),
            model_inference=model_inference,
        )
    for key, value in headers.items():
        response.headers[key] = value
    return response


@dataclass(frozen=True)
class _ChatWire:
    """Chat completions as a generation wire format (see app/generation.py)."""

    max_tokens: int | None
    stop: str | list[str] | None
    tool_call: ToolCall | None = None
    response_format: dict[str, Any] | None = None
    service_tier: str | None = None

    def build(self, deployment: Deployment, messages: list[Any]) -> dict[str, Any]:
        payload = engine.chat_completion_payload(
            model=deployment.name,
            messages=messages,
            max_tokens=self.max_tokens,
            stop=self.stop,
            tool_call=self.tool_call,
            structured=tools.structured_text(
                self.response_format, model=deployment.name, prompt=engine.last_user_message(messages)
            ),
        )
        if self.service_tier is not None:
            payload["service_tier"] = tools.served_tier(self.service_tier)
        return payload

    def completion(self, payload: dict[str, Any]) -> str:
        return payload["choices"][0]["message"]["content"] or ""

    def apply_filters(self, payload: dict[str, Any], prompt: FilterOutcome, output: FilterOutcome | None) -> None:
        choice = payload["choices"][0]
        if output is not None:
            if output.blocked:
                choice["message"]["content"] = ""
                choice["finish_reason"] = "content_filter"
            choice["content_filter_results"] = output.content_filter_result(include_jailbreak=False)
        payload["prompt_filter_results"] = [
            {"prompt_index": 0, "content_filter_results": prompt.content_filter_result(include_jailbreak=True)}
        ]


async def run_chat_completion(
    state: AppState,
    deployment: Deployment,
    request: Request,
    *,
    model_inference: bool = False,
) -> Response:
    body = await _read_json_body(request, model_inference=model_inference)
    if isinstance(body, JSONResponse):
        return body
    validated = _validate_chat_body(
        body,
        model_inference=model_inference,
        extra_parameters=request.headers.get("extra-parameters", "error"),
    )
    if isinstance(validated, JSONResponse):
        return validated
    body, messages = validated
    stream = body.get("stream", False)
    include_usage = _wants_stream_usage(body)
    max_tokens = body.get("max_tokens") if isinstance(body.get("max_tokens"), int) else None
    if max_tokens is None and isinstance(body.get("max_completion_tokens"), int):
        max_tokens = body["max_completion_tokens"]
    stop = body.get("stop")
    parsed_tools = _parse_tools(body, nested=True)
    if isinstance(parsed_tools, JSONResponse):
        return parsed_tools
    declared, (mode, forced) = parsed_tools
    response_format = _parse_format(body.get("response_format"), "response_format", nested=True)
    if isinstance(response_format, JSONResponse):
        return response_format
    service_tier = _parse_service_tier(body)
    if isinstance(service_tier, JSONResponse):
        return service_tier
    tool_call = tools.decide_tool_call(declared, mode, forced, messages, triggers=state.config.simulation_triggers)

    headers = _base_headers()
    generation = await generate(
        state,
        deployment,
        messages,
        _ChatWire(
            max_tokens=max_tokens,
            stop=stop,
            tool_call=tool_call,
            response_format=response_format,
            service_tier=service_tier,
        ),
        # A request that declares tools is never cached: whether it calls one depends on more than the prompt.
        cache_options=None
        if declared
        else _cache_options(max_tokens, stop, response_format=response_format, service_tier=service_tier),
    )
    if generation.blocked is not None:
        return _prompt_blocked(generation.blocked, headers, model_inference=model_inference)
    if generation.cache_status is not None:
        headers["x-semantic-cache"] = generation.cache_status
    if generation.cache_hit is not None:
        headers["x-semantic-cache-score"] = f"{generation.cache_hit.distance:.6f}"
        headers["age"] = str(int(generation.cache_hit.age_seconds))
    assert generation.payload is not None
    _note_tokens(request, generation.payload, cached=generation.cache_hit is not None)
    return _respond(generation.payload, stream=stream, include_usage=include_usage, headers=headers)


def _validate_embeddings_body(
    body: dict[str, Any],
    deployment: Deployment,
    *,
    model_inference: bool,
    extra_parameters: str = "error",
) -> tuple[dict[str, Any], list[str], int, str] | JSONResponse:
    supported = (
        _MODEL_INFERENCE_EMBEDDING_FIELDS
        if model_inference
        else {
            "dimensions",
            "encoding_format",
            "input",
            "input_type",
            "model",
            "user",
        }
    )
    if model_inference:
        prepared = _prepare_model_inference_body(body, supported, extra_parameters)
        if isinstance(prepared, JSONResponse):
            return prepared
        body = prepared
    for field in body:
        if field not in supported:
            return _unsupported_parameter(field, body[field], model_inference=model_inference)
    raw_input = body.get("input")
    if isinstance(raw_input, str):
        inputs = [raw_input]
    elif isinstance(raw_input, list) and raw_input and all(isinstance(item, str) for item in raw_input):
        inputs = raw_input
    elif isinstance(raw_input, list) and raw_input:
        return _validation_error(
            "Token array inputs are not supported by the simulator; send a string or an array of strings.",
            "input",
            model_inference=model_inference,
        )
    else:
        return _validation_error(
            "'input' is required (string or array of strings).", "input", model_inference=model_inference
        )
    input_type = body.get("input_type", "text")
    if input_type != "text":
        return _unsupported_parameter("input_type", input_type, model_inference=model_inference)
    encoding_format = body.get("encoding_format", "float")
    if encoding_format not in ("float", "base64"):
        return _unsupported_parameter("encoding_format", encoding_format, model_inference=model_inference)
    dimensions = deployment.dimensions
    if "dimensions" in body:
        requested = body["dimensions"]
        if isinstance(requested, bool) or not isinstance(requested, int) or not 8 <= requested <= deployment.dimensions:
            return _validation_error(
                f"'dimensions' must be between 8 and {deployment.dimensions} for this deployment.",
                "dimensions",
                model_inference=model_inference,
            )
        dimensions = requested
    if "user" in body and not isinstance(body["user"], str):
        return _validation_error("'user' must be a string.", "user", model_inference=model_inference)
    return body, inputs, dimensions, encoding_format


async def run_embeddings(
    state: AppState,
    deployment: Deployment,
    request: Request,
    *,
    model_inference: bool = False,
) -> Response:
    body = await _read_json_body(request, model_inference=model_inference)
    if isinstance(body, JSONResponse):
        return body
    validated = _validate_embeddings_body(
        body,
        deployment,
        model_inference=model_inference,
        extra_parameters=request.headers.get("extra-parameters", "error"),
    )
    if isinstance(validated, JSONResponse):
        return validated
    _, inputs, dimensions, encoding_format = validated

    latency = latency_ms(deployment)
    if latency > 0:
        await asyncio.sleep(latency / 1000)

    payload = engine.embeddings_payload(
        model=deployment.name,
        inputs=inputs,
        dimensions=dimensions,
        encoding_format=encoding_format,
    )
    _note_tokens(request, payload)
    return JSONResponse(content=payload, headers=_base_headers())


def _text_of(content: Any, field: str, part_types: tuple[str, ...]) -> str | JSONResponse:
    """The text of a Responses message's content: a string, or text parts of the given types."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        return errors.openai_error(400, "Responses message content must be text.", param=field)
    parts: list[str] = []
    for index, part in enumerate(content):
        if not isinstance(part, dict) or part.get("type") not in part_types:
            return errors.openai_error(
                400,
                "Only text content is supported by the simulator.",
                param=f"{field}[{index}]",
                code="parameter_not_supported",
            )
        if not isinstance(part.get("text"), str):
            return errors.openai_error(
                400, "Responses text content requires a string 'text'.", param=f"{field}[{index}].text"
            )
        parts.append(part["text"])
    return "".join(parts)


Entry = tuple[dict[str, Any], dict[str, Any]]


def _input_entry(raw_item: Any, field: str) -> Entry | JSONResponse:  # noqa: C901 - one branch per item type
    """One Responses input item as (the item as stored and listed, the chat message it stands for)."""
    if not isinstance(raw_item, dict):
        return errors.openai_error(400, f"'{field}' must be an input item object.", param=field)
    kind = raw_item.get("type", "message")
    if kind == "function_call":
        call_id, name, arguments = raw_item.get("call_id"), raw_item.get("name"), raw_item.get("arguments")
        if not all(isinstance(value, str) and value for value in (call_id, name)) or not isinstance(arguments, str):
            return errors.openai_error(400, f"'{field}' needs string 'call_id', 'name' and 'arguments'.", param=field)
        item_id = raw_item.get("id")
        item = {
            "id": item_id if isinstance(item_id, str) and item_id else f"fc_{uuid.uuid4().hex[:24]}",
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": arguments,
            "status": "completed",
        }
        call = {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
        return item, {"role": "assistant", "content": None, "tool_calls": [call]}
    if kind == "function_call_output":
        call_id, output = raw_item.get("call_id"), raw_item.get("output")
        if not isinstance(call_id, str) or not call_id or not isinstance(output, str):
            return errors.openai_error(400, f"'{field}' needs string 'call_id' and 'output'.", param=field)
        item = {
            "id": f"fco_{uuid.uuid4().hex[:24]}",
            "type": "function_call_output",
            "call_id": call_id,
            "output": output,
            "status": "completed",
        }
        return item, {"role": "tool", "tool_call_id": call_id, "content": output}
    if kind != "message":
        return errors.openai_error(
            400,
            "Only message, function_call and function_call_output input items are supported by the simulator.",
            param=f"{field}.type",
            code="parameter_not_supported",
        )
    role = raw_item.get("role")
    if not isinstance(role, str) or role not in _MESSAGE_ROLES or role == "tool":
        return errors.openai_error(400, "Responses input messages must use a supported text role.", param="input")
    # A client may send an earlier answer back as input: its parts are output_text.
    part_type = "output_text" if role == "assistant" else "input_text"
    text = _text_of(raw_item.get("content"), f"{field}.content", (part_type, "input_text", "text"))
    if isinstance(text, JSONResponse):
        return text
    item = {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": role,
        "content": [{"type": part_type, "text": text}],
    }
    return item, {"role": role, "content": text}


def response_input_entries(raw_input: Any, field: str = "input") -> list[Entry] | JSONResponse:
    """Responses ``input`` (or a conversation's ``items``) as entries, oldest first."""
    if isinstance(raw_input, str):
        raw_input = [{"type": "message", "role": "user", "content": raw_input}]
    if not isinstance(raw_input, list) or not raw_input:
        return errors.openai_error(400, f"'{field}' is required (string or array).", param=field)
    entries: list[Entry] = []
    for index, raw_item in enumerate(raw_input):
        entry = _input_entry(raw_item, f"{field}[{index}]")
        if isinstance(entry, JSONResponse):
            return entry
        entries.append(entry)
    return entries


def _output_entry(payload: dict[str, Any]) -> Entry:
    """A response's output as an entry, for the response it is chained to or the conversation it joins."""
    item = payload["output"][0]
    if item["type"] == "function_call":
        call = {
            "id": item["call_id"],
            "type": "function",
            "function": {"name": item["name"], "arguments": item["arguments"]},
        }
        return item, {"role": "assistant", "content": None, "tool_calls": [call]}
    return item, {"role": "assistant", "content": item["content"][0]["text"]}


@dataclass(frozen=True)
class _ResponsesRequest:
    body: dict[str, Any]
    entries: list[Entry]
    declared: list[FunctionTool]
    tool_choice: ToolChoice
    text_format: dict[str, Any] | None
    service_tier: str | None
    previous_response_id: str | None
    conversation: str | None


def _validate_responses_body(body: dict[str, Any]) -> _ResponsesRequest | JSONResponse:  # noqa: C901 - one check per field
    supported = {
        "conversation",
        "input",
        "instructions",
        "max_output_tokens",
        "metadata",
        "model",
        "parallel_tool_calls",
        "previous_response_id",
        "service_tier",
        "stream",
        "store",
        "temperature",
        "text",
        "tool_choice",
        "tools",
        "top_p",
        "truncation",
    }
    for field in body:
        if field in _UNSUPPORTED_RESPONSE_FIELDS or field not in supported:
            return _unsupported_parameter(field, body[field], model_inference=False)
    if "instructions" in body and not isinstance(body["instructions"], str):
        return _validation_error("'instructions' must be a string.", "instructions", model_inference=False)
    max_output_tokens = _positive_integer(body.get("max_output_tokens"), "max_output_tokens", model_inference=False)
    if isinstance(max_output_tokens, JSONResponse):
        return max_output_tokens
    for field in ("temperature", "top_p"):
        low, high = (0.0, 2.0) if field == "temperature" else (0.0, 1.0)
        value = _validate_range(body.get(field), field, low, high, model_inference=False)
        if isinstance(value, JSONResponse):
            return value
    for field in ("stream", "store"):
        if field in body and not isinstance(body[field], bool):
            return _validation_error(f"'{field}' must be a boolean.", field, model_inference=False)
    metadata = body.get("metadata", {})
    if not _is_metadata(metadata):
        return _validation_error(
            "'metadata' must be an object of string keys and values.", "metadata", model_inference=False
        )
    text_format: dict[str, Any] | None | JSONResponse = None
    if "text" in body:
        text = body["text"]
        if not isinstance(text, dict) or set(text) - {"format"} or not isinstance(text.get("format"), dict):
            return _unsupported_parameter("text", text, model_inference=False)
        text_format = _parse_format(text["format"], "text.format", nested=False)
        if isinstance(text_format, JSONResponse):
            return text_format
    truncation = body.get("truncation", "disabled")
    if truncation != "disabled":
        return _unsupported_parameter("truncation", truncation, model_inference=False)
    parsed_tools = _parse_tools(body, nested=False)
    if isinstance(parsed_tools, JSONResponse):
        return parsed_tools
    service_tier = _parse_service_tier(body)
    if isinstance(service_tier, JSONResponse):
        return service_tier
    previous = body.get("previous_response_id")
    if previous is not None and (not isinstance(previous, str) or not previous):
        return _validation_error(
            "'previous_response_id' must be a response id.", "previous_response_id", model_inference=False
        )
    conversation = body.get("conversation")
    if isinstance(conversation, dict):
        conversation = conversation.get("id")
    if (
        "conversation" in body
        and body["conversation"] is not None
        and (not isinstance(conversation, str) or not conversation)
    ):
        return _validation_error(
            "'conversation' must be a conversation id or an object with one.", "conversation", model_inference=False
        )
    if previous is not None and conversation is not None:
        return _validation_error(
            "Send 'previous_response_id' or 'conversation', not both.", "conversation", model_inference=False
        )
    entries = response_input_entries(body.get("input"))
    if isinstance(entries, JSONResponse):
        return entries
    return _ResponsesRequest(
        body=body,
        entries=entries,
        declared=parsed_tools[0],
        tool_choice=parsed_tools[1],
        text_format=text_format,
        service_tier=service_tier,
        previous_response_id=previous,
        conversation=conversation,
    )


def _is_metadata(value: Any) -> bool:
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


@dataclass(frozen=True)
class _ResponsesWire:
    """The Responses surface as a generation wire format (see app/generation.py)."""

    request: _ResponsesRequest
    tool_call: ToolCall | None

    def build(self, deployment: Deployment, messages: list[Any]) -> dict[str, Any]:
        request, body = self.request, self.request.body
        text_format = body["text"]["format"] if "text" in body else None
        payload = engine.responses_payload(
            model=deployment.name,
            messages=messages,
            max_output_tokens=body.get("max_output_tokens"),
            instructions=body.get("instructions"),
            metadata=body.get("metadata", {}),
            temperature=body.get("temperature"),
            top_p=body.get("top_p"),
            store=body.get("store", True),
            tool_call=self.tool_call,
            structured=tools.structured_text(
                request.text_format, model=deployment.name, prompt=engine.last_user_message(messages)
            ),
            text_format=text_format,
            tools=body.get("tools"),
            tool_choice=body.get("tool_choice"),
            parallel_tool_calls=body.get("parallel_tool_calls", True),
            previous_response_id=request.previous_response_id,
            conversation=request.conversation,
        )
        if request.service_tier is not None:
            payload["service_tier"] = tools.served_tier(request.service_tier)
        return payload

    def completion(self, payload: dict[str, Any]) -> str:
        item = payload["output"][0]
        return item["content"][0]["text"] if item["type"] == "message" else ""

    def apply_filters(self, payload: dict[str, Any], prompt: FilterOutcome, output: FilterOutcome | None) -> None:
        # Azure's extension to the Responses object: one entry per checked text.
        # The documented example carries these three fields; the offsets and
        # ``task_adherence`` in Azure's schema are left out.
        payload["content_filters"] = [
            {
                "source_type": "prompt",
                "blocked": False,
                "content_filter_results": prompt.content_filter_result(include_jailbreak=True),
            }
        ]
        if output is not None:
            payload["content_filters"].append(
                {
                    "source_type": "completion",
                    "blocked": output.blocked,
                    "content_filter_results": output.content_filter_result(include_jailbreak=False),
                }
            )
        # A filtered answer is an incomplete response.
        if output is not None and output.blocked:
            payload["output"][0]["content"][0]["text"] = ""
            payload["output_text"] = ""
            payload["status"] = "incomplete"
            payload["completed_at"] = None
            payload["output"][0]["status"] = "incomplete"
            payload["incomplete_details"] = {"reason": "content_filter"}


async def run_responses(state: AppState, deployment: Deployment, request: Request) -> Response:
    body = await _read_json_body(request)
    if isinstance(body, JSONResponse):
        return body
    validated = _validate_responses_body(body)
    if isinstance(validated, JSONResponse):
        return validated
    stream = body.get("stream", False)

    # What came before this request: a stored response's turns, or a conversation's.
    history: list[dict[str, Any]] = []
    if validated.previous_response_id is not None:
        previous = state.responses.get(validated.previous_response_id)
        if previous is None:
            return errors.openai_error(
                400,
                f"Previous response with id '{validated.previous_response_id}' not found.",
                param="previous_response_id",
                code="previous_response_not_found",
            )
        history = previous.context
    elif validated.conversation is not None:
        found = state.conversations.messages(validated.conversation)
        if found is None:
            return errors.conversation_not_found(validated.conversation)
        history = found
    input_items = [item for item, _ in validated.entries]
    context = history + [message for _, message in validated.entries]
    messages = list(context)
    if isinstance(body.get("instructions"), str):
        messages.insert(0, {"role": "system", "content": body["instructions"]})
    mode, forced = validated.tool_choice
    tool_call = tools.decide_tool_call(
        validated.declared, mode, forced, context, triggers=state.config.simulation_triggers
    )

    headers = _base_headers()
    generation = await generate(state, deployment, messages, _ResponsesWire(validated, tool_call))
    if generation.blocked is not None:
        return _prompt_blocked(generation.blocked, headers, responses=True)
    payload = generation.payload
    assert payload is not None
    _note_tokens(request, payload)
    output_entry = _output_entry(payload)
    if payload.get("store", True):
        state.responses.put(payload, input_items, [*context, output_entry[1]])
    if validated.conversation is not None:
        state.conversations.append(validated.conversation, [*validated.entries, output_entry])
    if stream:
        return StreamingResponse(
            _replay(engine.response_sse_chunks(payload)),
            media_type="text/event-stream",
            headers=headers,
        )
    return JSONResponse(content=payload, headers=headers)
