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
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from app import engine, errors, model_rules, tools, wire
from app.config import Deployment
from app.content_safety import FilterOutcome
from app.generation import generate, latency_ms
from app.state import AppState
from app.tools import ToolCall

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


def _prepare_model_inference_body(
    body: dict[str, Any], supported: set[str], extra_parameters: str
) -> dict[str, Any] | JSONResponse:
    """Apply the documented ``extra-parameters`` policy before validation."""
    if extra_parameters not in _MODEL_INFERENCE_EXTRA_PARAMETERS:
        return wire.validation_error(
            "'extra-parameters' must be 'error', 'drop', or 'pass-through'.",
            "extra-parameters",
            model_inference=True,
        )
    if "extra-parameters" in body:
        return wire.unsupported_parameter("extra-parameters", body["extra-parameters"], model_inference=True)
    unsupported = [key for key in body if key != "extra-parameters" and key not in supported]
    if extra_parameters == "drop":
        return {key: value for key, value in body.items() if key not in unsupported}
    if unsupported:
        if extra_parameters == "pass-through":
            return wire.unsupported_parameter("extra-parameters", extra_parameters, model_inference=True)
        return wire.unsupported_parameter(unsupported[0], body[unsupported[0]], model_inference=True)
    return {key: value for key, value in body.items() if key != "extra-parameters"}


def _message_text(message: dict[str, Any], *, field: str = "messages") -> str | JSONResponse:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        return wire.validation_error(
            f"'{field}' content must be a string or non-empty array.", field, model_inference=False
        )
    parts: list[str] = []
    for index, part in enumerate(content):
        if not isinstance(part, dict) or part.get("type") != "text":
            return wire.validation_error(
                f"Only text content is supported in {field}[{index}].",
                field,
                model_inference=False,
            )
        text = part.get("text")
        if not isinstance(text, str):
            return wire.validation_error(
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


def _validate_messages(messages: Any, *, model_inference: bool) -> list[dict[str, Any]] | JSONResponse:
    if not isinstance(messages, list) or not messages:
        return wire.validation_error(
            "'messages' is required and must be a non-empty array.", "messages", model_inference=model_inference
        )
    validated: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        field = f"messages.{index}"
        if not isinstance(message, dict):
            return wire.validation_error(f"{field} must be an object.", field, model_inference=model_inference)
        role = message.get("role")
        if not isinstance(role, str) or role not in _MESSAGE_ROLES:
            return wire.validation_error(
                f"{field}.role must be one of {sorted(_MESSAGE_ROLES)}.",
                f"{field}.role",
                model_inference=model_inference,
            )
        if model_inference and role == "tool":
            return wire.unsupported_parameter("messages.role", role, model_inference=True)
        if model_inference and "tool_calls" in message:
            return wire.unsupported_parameter("messages.tool_calls", message["tool_calls"], model_inference=True)
        if role == "tool" and (not isinstance(message.get("tool_call_id"), str) or not message["tool_call_id"]):
            return wire.validation_error(
                f"{field}.tool_call_id is required for a tool message.", f"{field}.tool_call_id", model_inference=False
            )
        if "tool_calls" in message:
            if role != "assistant" or not _valid_tool_calls(message["tool_calls"]):
                return wire.validation_error(
                    f"{field}.tool_calls must be a non-empty array of function calls on an assistant message.",
                    f"{field}.tool_calls",
                    model_inference=False,
                )
            if message.get("content") is None:
                # An assistant turn that only called a tool has no text.
                validated.append(message)
                continue
        text = _message_text(message, field=field)
        if isinstance(text, JSONResponse):
            if model_inference:
                return wire.unsupported_parameter(field, message.get("content"), model_inference=True)
            return text
        validated.append(message)
    return validated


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
            "reasoning_effort",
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
        # Everything not listed is refused by name: audio, logprobs, modalities,
        # prediction and the legacy functions/function_call among them.
        if field not in supported:
            return wire.unsupported_parameter(field, body[field], model_inference=model_inference)
    messages = _validate_messages(body.get("messages"), model_inference=model_inference)
    if isinstance(messages, JSONResponse):
        return messages
    max_tokens = body.get("max_tokens")
    max_completion_tokens = body.get("max_completion_tokens")
    if max_tokens is not None and max_completion_tokens is not None:
        return wire.validation_error(
            "Only one of 'max_tokens' or 'max_completion_tokens' may be provided.",
            "max_tokens",
            model_inference=model_inference,
        )
    for field in ("max_tokens", "max_completion_tokens"):
        validator = wire.non_negative_integer if model_inference else wire.positive_integer
        value = validator(body.get(field), field, model_inference=model_inference)
        if isinstance(value, JSONResponse):
            return value
    n = body.get("n", 1)
    if isinstance(n, bool) or not isinstance(n, int) or n != 1:
        return wire.unsupported_parameter("n", n, model_inference=model_inference)
    for field in ("temperature", "top_p"):
        # Azure OpenAI takes a temperature up to 2; the Model Inference API stops at 1.
        high = 2.0 if field == "temperature" and not model_inference else 1.0
        value = wire.validate_range(body.get(field), field, 0.0, high, model_inference=model_inference)
        if isinstance(value, JSONResponse):
            return value
    for field in ("presence_penalty", "frequency_penalty"):
        value = wire.validate_range(body.get(field), field, -2.0, 2.0, model_inference=model_inference)
        if isinstance(value, JSONResponse):
            return value
    if "seed" in body and (isinstance(body["seed"], bool) or not isinstance(body["seed"], int)):
        return wire.validation_error("'seed' must be an integer.", "seed", model_inference=model_inference)
    if "user" in body and not isinstance(body["user"], str):
        return wire.validation_error("'user' must be a string.", "user", model_inference=model_inference)
    stop = body.get("stop")
    if stop is not None and not (
        (isinstance(stop, str) and bool(stop))
        or (
            isinstance(stop, list)
            and 1 <= len(stop) <= 4
            and all(isinstance(item, str) and bool(item) for item in stop)
        )
    ):
        return wire.validation_error(
            "'stop' must be a string or an array of up to four strings.", "stop", model_inference=model_inference
        )
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        return wire.validation_error("'stream' must be a boolean.", "stream", model_inference=model_inference)
    stream_options = body.get("stream_options")
    if stream_options is not None:
        if not isinstance(stream_options, dict) or set(stream_options) - {"include_usage"}:
            return wire.validation_error(
                "'stream_options' only supports 'include_usage'.", "stream_options", model_inference=model_inference
            )
        if not isinstance(stream_options.get("include_usage"), bool):
            return wire.validation_error(
                "'stream_options.include_usage' must be a boolean.", "stream_options", model_inference=model_inference
            )
        if not stream:
            return wire.validation_error(
                "'stream_options' requires 'stream': true.", "stream_options", model_inference=model_inference
            )
    return body, messages


def _wants_stream_usage(body: dict[str, Any]) -> bool:
    stream_options = body.get("stream_options")
    return isinstance(stream_options, dict) and stream_options.get("include_usage") is True


def _respond(payload: dict[str, Any], *, stream: bool, include_usage: bool, headers: dict[str, str]) -> Response:
    if stream:
        return StreamingResponse(
            wire.replay(engine.sse_chunks(payload, include_usage=include_usage)),
            media_type="text/event-stream",
            headers=headers,
        )
    return JSONResponse(content=payload, headers=headers)


@dataclass(frozen=True)
class _ChatWire:
    """Chat completions as a generation wire format (see app/generation.py)."""

    max_tokens: int | None
    stop: str | list[str] | None
    tool_call: ToolCall | None = None
    response_format: dict[str, Any] | None = None
    service_tier: str | None = None
    reasoning_effort: str | None = None

    def build(self, deployment: Deployment, messages: list[Any], prompt_text: str | None) -> dict[str, Any]:
        payload = engine.chat_completion_payload(
            model=deployment.name,
            messages=messages,
            prompt_text=prompt_text,
            max_tokens=self.max_tokens,
            stop=self.stop,
            tool_call=self.tool_call,
            structured=tools.structured_text(
                self.response_format, model=deployment.name, prompt=engine.last_user_message(messages)
            ),
            reasoning_effort=self.reasoning_effort,
        )
        if self.service_tier is not None:
            payload["service_tier"] = tools.served_tier(self.service_tier)
        return payload

    def cache_options(self) -> str:
        """The semantic-cache key part for the request options that change the answer.

        Built from the fields ``build`` reads, so an option cannot shape the
        answer without also separating its cache entries. The newer
        options appear only when set, which keeps older keys as they were.
        """
        options: dict[str, Any] = {"max_tokens": self.max_tokens, "stop": self.stop}
        if self.response_format:
            options["response_format"] = self.response_format
        if self.service_tier:
            options["service_tier"] = self.service_tier
        if self.reasoning_effort:
            options["reasoning_effort"] = self.reasoning_effort
        return json.dumps(options, sort_keys=True, separators=(",", ":"))

    def completion(self, payload: dict[str, Any]) -> str:
        return payload["choices"][0]["message"]["content"] or ""

    def refuse(
        self, deployment: Deployment, messages: list[Any], prompt_text: str, prompt: FilterOutcome
    ) -> dict[str, Any] | None:
        return None

    def apply_filters(self, payload: dict[str, Any], prompt: FilterOutcome, output: FilterOutcome | None) -> None:
        choice = payload["choices"][0]
        if output is not None:
            if output.blocked:
                choice["message"]["content"] = ""
                choice["finish_reason"] = "content_filter"
            # A live reply with no text and no call, cut short by reasoning, had nothing checked: {}.
            empty = not choice["message"].get("content") and not choice["message"].get("tool_calls")
            choice["content_filter_results"] = (
                {} if empty and not output.blocked else output.content_filter_result(include_jailbreak=False)
            )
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
    body = await wire.read_json_body(request, model_inference=model_inference)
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
    parsed_tools = wire.parse_tools(body, nested=True)
    if isinstance(parsed_tools, JSONResponse):
        return parsed_tools
    declared, (mode, forced) = parsed_tools
    if not model_inference:
        refused = model_rules.refuse_chat(deployment, body, tools=bool(declared))
        if refused is not None:
            return refused
    response_format = wire.parse_format(body.get("response_format"), "response_format", nested=True)
    if isinstance(response_format, JSONResponse):
        return response_format
    service_tier = wire.parse_service_tier(body)
    if isinstance(service_tier, JSONResponse):
        return service_tier
    reasoning_effort = wire.parse_reasoning_effort(body.get("reasoning_effort"), "reasoning_effort", chat=True)
    if isinstance(reasoning_effort, JSONResponse):
        return reasoning_effort
    tool_call = tools.decide_tool_call(declared, mode, forced, messages, triggers=state.config.simulation_triggers)
    if not model_inference:
        # Chat reports no effort, so one that spends nothing is the same as none.
        effort, spent = model_rules.effort_for(deployment, reasoning_effort, messages, tool_call)
        reasoning_effort = effort if spent else None

        if model_rules.budget_too_small(
            deployment, max_tokens, tool_call=tool_call is not None, formatted=(response_format or {}).get("type")
        ):
            return errors.openai_error(400, model_rules.UNFINISHED, metered=True)

    chat = _ChatWire(
        max_tokens=max_tokens,
        stop=stop,
        tool_call=tool_call,
        response_format=response_format,
        service_tier=service_tier,
        reasoning_effort=reasoning_effort,
    )
    headers: dict[str, str] = {}
    generation = await generate(
        state,
        deployment,
        messages,
        chat,
        # A request that declares tools is never cached: whether it calls one depends on more than the prompt.
        # Nor is a strict format: its cache key sorts the schema's keys, so it cannot keep their order.
        cache_options=None if declared or (response_format or {}).get("strict") else chat.cache_options(),
    )
    if generation.blocked is not None:
        return wire.prompt_blocked(request, generation.blocked, model_inference=model_inference)
    if generation.cache_status is not None:
        headers["x-semantic-cache"] = generation.cache_status
    if generation.cache_hit is not None:
        headers["x-semantic-cache-score"] = f"{generation.cache_hit.distance:.6f}"
        headers["age"] = str(int(generation.cache_hit.age_seconds))
    assert generation.payload is not None
    wire.note_tokens(request, generation.payload, cached=generation.cache_hit is not None)
    return _respond(generation.payload, stream=stream, include_usage=include_usage, headers=headers)


# What Azure OpenAI and OpenAI accept in one embeddings request; token limits are not modelled.
_EMBEDDINGS_MAX_INPUTS = 2048


def _embeddings_input_limits(inputs: list[str], *, is_list: bool) -> tuple[str, str | None] | None:
    """The message and param for the first input the OpenAI-compatible surfaces refuse, if any."""
    if len(inputs) > _EMBEDDINGS_MAX_INPUTS:
        return (
            f"Invalid 'input': array too long. Expected an array with maximum length {_EMBEDDINGS_MAX_INPUTS}, "
            f"but got an array with length {len(inputs)} instead.",
            "input",
        )
    # A lone empty string is embedded, for no tokens; one inside a list is refused.
    empty = next((index for index, text in enumerate(inputs) if not text), None) if is_list else None
    return None if empty is None else (f"Invalid 'input[{empty}]': input cannot be an empty string.", None)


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
            return wire.unsupported_parameter(field, body[field], model_inference=model_inference)
    raw_input = body.get("input")
    if raw_input == []:
        # Live answered this, and an empty string in a list, alike on all three routes, Model Inference included.
        return errors.openai_error(400, "Invalid 'input': input cannot be an empty array.", metered=True)
    if isinstance(raw_input, str):
        inputs = [raw_input]
    elif isinstance(raw_input, list) and raw_input and all(isinstance(item, str) for item in raw_input):
        inputs = raw_input
    elif isinstance(raw_input, list) and raw_input:
        return wire.validation_error(
            "Token array inputs are not supported by the simulator; send a string or an array of strings.",
            "input",
            model_inference=model_inference,
        )
    else:
        return wire.validation_error(
            "'input' is required (string or array of strings).", "input", model_inference=model_inference
        )
    refused = _embeddings_input_limits(inputs, is_list=isinstance(raw_input, list))
    if refused is not None:
        # Live sent the rate headers with the refusal of an empty string. Too many inputs was not recorded.
        return errors.openai_error(400, refused[0], param=refused[1], metered=len(inputs) <= _EMBEDDINGS_MAX_INPUTS)
    input_type = body.get("input_type", "text")
    if input_type != "text":
        return wire.unsupported_parameter("input_type", input_type, model_inference=model_inference)
    encoding_format = body.get("encoding_format", "float")
    if encoding_format not in ("float", "base64"):
        return wire.unsupported_parameter("encoding_format", encoding_format, model_inference=model_inference)
    dimensions = deployment.dimensions
    if "dimensions" in body:
        requested = body["dimensions"]
        if isinstance(requested, bool) or not isinstance(requested, int) or not 8 <= requested <= deployment.dimensions:
            return wire.validation_error(
                f"'dimensions' must be between 8 and {deployment.dimensions} for this deployment.",
                "dimensions",
                model_inference=model_inference,
            )
        dimensions = requested
    if "user" in body and not isinstance(body["user"], str):
        return wire.validation_error("'user' must be a string.", "user", model_inference=model_inference)
    return body, inputs, dimensions, encoding_format


async def run_embeddings(
    state: AppState,
    deployment: Deployment,
    request: Request,
    *,
    model_inference: bool = False,
) -> Response:
    body = await wire.read_json_body(request, model_inference=model_inference)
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
    wire.note_tokens(request, payload)
    return JSONResponse(content=payload)
