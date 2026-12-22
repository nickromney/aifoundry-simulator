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
from starlette.responses import JSONResponse, Response

from app import engine, model_rules, refusals, tools, wire
from app.config import Deployment
from app.content_safety import FilterOutcome
from app.generation import generate, latency_ms
from app.refusals import Endpoint, Publisher, Refusal
from app.state import AppState
from app.tools import ToolCall
from app.wire import Answer

_MESSAGE_ROLES = {"assistant", "developer", "system", "tool", "user"}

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


# Chat fields the service takes and the simulator does nothing with. It says so, where live would not have refused.
_CHAT_NOT_SIMULATED = {
    "audio",
    "data_sources",
    "function_call",
    "functions",
    "logit_bias",
    "logprobs",
    "max_completion_tokens",
    "metadata",
    "modalities",
    "n",
    "parallel_tool_calls",
    "prediction",
    "prompt_cache_key",
    "prompt_cache_retention",
    "reasoning_effort",
    "response_format",
    "safety_identifier",
    "service_tier",
    "store",
    "stream_options",
    "tool_choice",
    "tools",
    "top_logprobs",
    "user",
    "user_security_context",
    "verbosity",
    "web_search_options",
}


@dataclass(frozen=True)
class _ChatModel:
    """What of a chat deployment's model decides how its requests are checked and refused."""

    publisher: Publisher = Publisher.AZURE_OPENAI
    reasons: bool = True

    @property
    def openai(self) -> bool:
        return self.publisher is Publisher.AZURE_OPENAI


def _field_refused(field: str, value: Any, model: _ChatModel) -> Refusal:
    if field in _CHAT_NOT_SIMULATED:
        return refusals.unsupported(field, value)
    return refusals.unknown_field(field, value, publisher=model.publisher, reasons=model.reasons)


# What Phi's server read as true or false, as the validator it names does; live took 1 and "true".
_LOOSE_BOOLEANS = {
    **dict.fromkeys((1, "1", "true", "t", "yes", "y", "on"), True),
    **dict.fromkeys((0, "0", "false", "f", "no", "n", "off"), False),
}


# Phi answered with ``logprobs`` and an unknown ``service_tier`` as it did without them. The rest it may act on.
_PHI_MAY_READ = _CHAT_NOT_SIMULATED - {"logprobs", "service_tier"}


def _stream_flag(body: dict[str, Any], model: _ChatModel) -> bool:
    stream = body.get("stream", False)
    if isinstance(stream, bool):
        return stream
    loose = stream.lower() if isinstance(stream, str) else stream
    if model.publisher is Publisher.PHI and isinstance(loose, int | str) and loose in _LOOSE_BOOLEANS:
        return _LOOSE_BOOLEANS[loose]
    raise refusals.not_a_boolean("stream", stream, "'stream' must be a boolean.", model.publisher)


def _message_text(message: dict[str, Any], *, field: str = "messages") -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        raise refusals.invalid(f"'{field}' content must be a string or non-empty array.", field)
    parts: list[str] = []
    for index, part in enumerate(content):
        if not isinstance(part, dict) or part.get("type") != "text":
            raise refusals.invalid(f"Only text content is supported in {field}[{index}].", field)
        text = part.get("text")
        if not isinstance(text, str):
            raise refusals.invalid(f"{field}[{index}].text must be a string.", field)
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


def _refuse_messages(messages: Any, model: _ChatModel) -> None:
    if isinstance(messages, list) and messages:
        return
    problem = "'messages' is required and must be a non-empty array."
    if messages is None:
        raise refusals.invalid(problem, "messages")
    if isinstance(messages, list):
        raise refusals.no_messages(problem, model.publisher)
    raise refusals.messages_not_a_list(messages, problem, model.publisher)


def _check_role(index: int, message: Any, *, model_inference: bool, model: _ChatModel) -> str:
    field = f"messages.{index}"
    if not isinstance(message, dict):
        raise refusals.invalid(f"{field} must be an object.", field)
    role = message.get("role")
    if role == "function" and model.openai:
        # Live lists it among the roles it takes.
        raise refusals.unsupported(f"{field}.role", role)
    if not isinstance(role, str) or role not in _MESSAGE_ROLES:
        problem = f"{field}.role must be one of {sorted(_MESSAGE_ROLES)}."
        raise refusals.unknown_role(index, role, problem, model.publisher)
    if model_inference and role == "tool":
        raise refusals.unsupported("messages.role", role)
    if model_inference and "tool_calls" in message:
        raise refusals.unsupported("messages.tool_calls", message["tool_calls"])
    if role == "tool" and (not isinstance(message.get("tool_call_id"), str) or not message["tool_call_id"]):
        raise refusals.invalid(f"{field}.tool_call_id is required for a tool message.", f"{field}.tool_call_id")
    return role


def _only_called_a_tool(message: dict[str, Any], role: str, field: str) -> bool:
    """Whether an assistant turn carries tool calls and no text; refuses tool calls anywhere else."""
    if "tool_calls" not in message:
        return False
    if role != "assistant" or not _valid_tool_calls(message["tool_calls"]):
        raise refusals.invalid(
            f"{field}.tool_calls must be a non-empty array of function calls on an assistant message.",
            f"{field}.tool_calls",
        )
    return message.get("content") is None


def _validate_messages(messages: Any, *, model_inference: bool, model: _ChatModel) -> list[dict[str, Any]]:
    _refuse_messages(messages, model)
    for index, message in enumerate(messages):
        field = f"messages.{index}"
        role = _check_role(index, message, model_inference=model_inference, model=model)
        if _only_called_a_tool(message, role, field):
            continue
        try:
            _message_text(message, field=field)
        except Refusal:
            if model_inference:
                raise refusals.unsupported(field, message.get("content")) from None
            raise
    return list(messages)


_CHAT_FIELDS = frozenset(
    {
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


def _supported_fields(body: dict[str, Any], *, model_inference: bool, model: _ChatModel) -> dict[str, Any]:
    """The body without the fields Phi's server ignored; refuses any other field the route does not take."""
    supported = _MODEL_INFERENCE_CHAT_FIELDS if model_inference else _CHAT_FIELDS
    for field in body:
        if field in supported:
            continue
        if model_inference and model.publisher is Publisher.PHI and field not in _PHI_MAY_READ:
            continue
        raise _field_refused(field, body[field], model)
    return {field: value for field, value in body.items() if field in supported}


def _check_sampling(body: dict[str, Any], *, model_inference: bool, model: _ChatModel) -> None:
    if body.get("max_tokens") is not None and body.get("max_completion_tokens") is not None:
        raise refusals.invalid("Only one of 'max_tokens' or 'max_completion_tokens' may be provided.", "max_tokens")
    validator = wire.non_negative_integer if model_inference else wire.positive_integer
    for field in ("max_tokens", "max_completion_tokens"):
        validator(body.get(field), field)
    n = body.get("n", 1)
    if isinstance(n, bool) or not isinstance(n, int) or n != 1:
        raise refusals.unsupported("n", n)
    # Azure OpenAI and Phi took a temperature up to 2, and Mistral up to 1.
    hottest = 1.0 if model.publisher is Publisher.MISTRAL else 2.0
    for field, low, high in (
        ("temperature", 0.0, hottest),
        ("top_p", 0.0, 1.0),
        ("presence_penalty", -2.0, 2.0),
        ("frequency_penalty", -2.0, 2.0),
    ):
        wire.validate_range(body.get(field), field, low, high, publisher=model.publisher)
    if "seed" in body and (isinstance(body["seed"], bool) or not isinstance(body["seed"], int)):
        raise refusals.invalid("'seed' must be an integer.", "seed")
    if "user" in body and not isinstance(body["user"], str):
        raise refusals.invalid("'user' must be a string.", "user")


def _valid_stop(stop: Any) -> bool:
    if isinstance(stop, str):
        return bool(stop)
    return isinstance(stop, list) and 1 <= len(stop) <= 4 and all(isinstance(item, str) and item for item in stop)


def _check_stream_options(stream_options: Any, stream: bool) -> None:
    if stream_options is None:
        return
    if not isinstance(stream_options, dict) or set(stream_options) - {"include_usage"}:
        raise refusals.invalid("'stream_options' only supports 'include_usage'.", "stream_options")
    if not isinstance(stream_options.get("include_usage"), bool):
        raise refusals.invalid("'stream_options.include_usage' must be a boolean.", "stream_options")
    if not stream:
        raise refusals.invalid("'stream_options' requires 'stream': true.", "stream_options")


def _validate_chat_body(
    body: dict[str, Any], *, model_inference: bool, model: _ChatModel = _ChatModel()
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The body and its messages, checked. A field Phi does not know is taken off: its server ignored it."""
    body = _supported_fields(body, model_inference=model_inference, model=model)
    messages = _validate_messages(body.get("messages"), model_inference=model_inference, model=model)
    _check_sampling(body, model_inference=model_inference, model=model)
    stop = body.get("stop")
    if stop is not None and not _valid_stop(stop):
        raise refusals.invalid("'stop' must be a string or an array of up to four strings.", "stop")
    stream = _stream_flag(body, model)
    if "stream" in body:
        body["stream"] = stream
    _check_stream_options(body.get("stream_options"), stream)
    return body, messages


def _wants_stream_usage(body: dict[str, Any]) -> bool:
    stream_options = body.get("stream_options")
    return isinstance(stream_options, dict) and stream_options.get("include_usage") is True


def _respond(payload: dict[str, Any], *, stream: bool, include_usage: bool, headers: dict[str, str]) -> Response:
    if stream:
        return wire.RenderedStream(engine.sse_chunks(payload, include_usage=include_usage), headers=headers)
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
    endpoint: Endpoint,
) -> Answer:
    model_inference = endpoint is Endpoint.MODEL_INFERENCE
    body = await wire.read_json_body(request)
    model = _ChatModel(model_rules.publisher(deployment), model_rules.reasoning_model(deployment) is not None)
    body, messages = _validate_chat_body(body, model_inference=model_inference, model=model)
    stream = body.get("stream", False)
    include_usage = _wants_stream_usage(body)
    max_tokens = body.get("max_tokens") if isinstance(body.get("max_tokens"), int) else None
    if max_tokens is None and isinstance(body.get("max_completion_tokens"), int):
        max_tokens = body["max_completion_tokens"]
    stop = body.get("stop")
    declared, (mode, forced) = wire.parse_tools(body, nested=True)
    if not model_inference:
        model_rules.check_chat(deployment, body, tools=bool(declared))
    response_format = wire.parse_format(body.get("response_format"), "response_format", nested=True)
    service_tier = wire.parse_service_tier(body, chat=True, openai=model.openai)
    reasoning_effort = wire.parse_reasoning_effort(body.get("reasoning_effort"), "reasoning_effort", chat=True)
    tool_call = tools.decide_tool_call(declared, mode, forced, messages, triggers=state.config.simulation_triggers)
    if not model_inference:
        # Chat reports no effort, so one that spends nothing is the same as none.
        effort, spent = model_rules.effort_for(deployment, reasoning_effort, messages, tool_call)
        reasoning_effort = effort if spent else None

        if model_rules.budget_too_small(
            deployment, max_tokens, tool_call=tool_call is not None, formatted=(response_format or {}).get("type")
        ):
            raise refusals.azure_words(model_rules.UNFINISHED, metered=True)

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
        raise refusals.prompt_blocked(generation.blocked.content_filter_result(include_jailbreak=True))
    if generation.cache_status is not None:
        headers["x-semantic-cache"] = generation.cache_status
    if generation.cache_hit is not None:
        headers["x-semantic-cache-score"] = f"{max(0.0, generation.cache_hit.distance):.6f}"  # never "-0.000000"
        headers["age"] = str(int(generation.cache_hit.age_seconds))
    assert generation.payload is not None
    return Answer(
        _respond(generation.payload, stream=stream, include_usage=include_usage, headers=headers),
        tokens=generation.payload["usage"]["total_tokens"] if generation.cache_hit is None else 0,
        cache=generation.cache_status,
        streamed=stream,
    )


# What Azure OpenAI and OpenAI accept in one embeddings request; token limits are not modelled.
_EMBEDDINGS_MAX_INPUTS = 2048


def _embeddings_input_limits(inputs: list[str], *, is_list: bool) -> tuple[str, str | None] | None:
    """The message and param for the first input every endpoint refuses, if any."""
    if len(inputs) > _EMBEDDINGS_MAX_INPUTS:
        return (
            f"Invalid 'input': array too long. Expected an array with maximum length {_EMBEDDINGS_MAX_INPUTS}, "
            f"but got an array with length {len(inputs)} instead.",
            "input",
        )
    # A lone empty string is embedded, for no tokens; one inside a list is refused.
    empty = next((index for index, text in enumerate(inputs) if not text), None) if is_list else None
    return None if empty is None else (f"Invalid 'input[{empty}]': input cannot be an empty string.", None)


def _embeddings_inputs(raw_input: Any) -> list[str]:
    if raw_input == []:
        # Live answered this, and an empty string in a list, alike on all three routes, Model Inference included.
        raise refusals.azure_words("Invalid 'input': input cannot be an empty array.", metered=True)
    if isinstance(raw_input, str):
        return [raw_input]
    if isinstance(raw_input, list) and all(isinstance(item, str) for item in raw_input):
        return raw_input
    if isinstance(raw_input, list):
        raise refusals.invalid(
            "Token array inputs are not supported by the simulator; send a string or an array of strings.", "input"
        )
    if raw_input is None:
        raise refusals.invalid("'input' is required (string or array of strings).", "input")
    raise refusals.azure_words("Invalid 'input': expected a string or token array.", metered=True)


def _embeddings_dimensions(body: dict[str, Any], deployment: Deployment) -> int:
    if "dimensions" not in body:
        return deployment.dimensions
    requested = body["dimensions"]
    if isinstance(requested, bool) or not isinstance(requested, int):
        raise refusals.azure_words(f"{requested!r} is not of type 'integer' - 'dimensions'", metered=True)
    if requested < 1:
        words = f"Invalid value for 'dimensions' = {requested}. Must be greater than 0."
        raise refusals.azure_words(words, metered=True)
    if requested > deployment.dimensions:
        # Not recorded.
        raise refusals.invalid(
            f"'dimensions' must be between 1 and {deployment.dimensions} for this deployment.", "dimensions"
        )
    return requested


def _validate_embeddings_body(body: dict[str, Any], deployment: Deployment) -> tuple[list[str], int, str]:
    """The inputs, dimensions and encoding of an embeddings request. Live took any field it does not know."""
    raw_input = body.get("input")
    inputs = _embeddings_inputs(raw_input)
    refused = _embeddings_input_limits(inputs, is_list=isinstance(raw_input, list))
    if refused is not None:
        # Live sent the rate headers with the refusal of an empty string. Too many inputs was not recorded.
        raise refusals.azure_words(refused[0], param=refused[1], metered=len(inputs) <= _EMBEDDINGS_MAX_INPUTS)
    input_type = body.get("input_type", "text")
    if input_type != "text":
        raise refusals.unsupported("input_type", input_type)
    encoding_format = body.get("encoding_format", "float")
    if encoding_format not in ("float", "base64"):
        raise refusals.azure_words(
            f"Invalid value for 'encoding_format' = {encoding_format}. Supported values: ['float', 'base64'].",
            metered=True,
        )
    dimensions = _embeddings_dimensions(body, deployment)
    if "user" in body and not isinstance(body["user"], str):
        raise refusals.invalid("'user' must be a string.", "user")
    return inputs, dimensions, encoding_format


async def run_embeddings(
    state: AppState,
    deployment: Deployment,
    request: Request,
    endpoint: Endpoint,
) -> Answer:
    body = await wire.read_json_body(request)
    inputs, dimensions, encoding_format = _validate_embeddings_body(body, deployment)

    latency = latency_ms(deployment)
    if latency > 0:
        await asyncio.sleep(latency / 1000)

    payload = engine.embeddings_payload(
        model=deployment.name,
        inputs=inputs,
        dimensions=dimensions,
        encoding_format=encoding_format,
    )
    return Answer(JSONResponse(content=payload), tokens=payload["usage"]["total_tokens"])
