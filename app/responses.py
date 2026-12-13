"""The Responses wire format: ``POST /openai/v1/responses``.

Validates a Responses body, turns its input items into chat messages (with the
turns of a previous response or a conversation in front), runs the shared
generation order in app/generation.py, and stores what a later request can
continue from. ``response_input_entries`` is also how the conversation routes
read items.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import Any

from fastapi import Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from app import engine, errors, model_rules, tools, wire
from app.config import Deployment
from app.content_safety import FilterOutcome
from app.generation import generate
from app.model_rules import ReasoningModel
from app.response_store import EMPTY
from app.state import AppState
from app.tools import FunctionTool, ToolCall

_INPUT_ROLES = {"assistant", "developer", "system", "user"}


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


# An item and the chat message it stands for; None for a reasoning item, which stands for nothing.
Entry = tuple[dict[str, Any], dict[str, Any] | None]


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
    if kind == "reasoning":
        # A client that keeps its own history sends each answer's reasoning item back.
        item_id = raw_item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return errors.openai_error(400, f"'{field}' needs a string 'id'.", param=field)
        return dict(raw_item), None
    if kind != "message":
        return errors.openai_error(
            400,
            "Only message, function_call, function_call_output and reasoning input items are supported by the simulator.",
            param=f"{field}.type",
            code="parameter_not_supported",
        )
    role = raw_item.get("role")
    if not isinstance(role, str) or role not in _INPUT_ROLES:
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


def _output_entry(item: dict[str, Any]) -> Entry:
    """An output item as an entry, for the response it is chained to or the conversation it joins."""
    if item["type"] == "reasoning":
        return item, None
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
    tool_choice: wire.ToolChoice
    text_format: dict[str, Any] | None
    service_tier: str | None
    reasoning_effort: str | None
    reasoning_summary: str | None
    previous_response_id: str | None
    conversation: str | None


def _validate_responses_body(  # noqa: C901 - one check per field
    body: dict[str, Any], rules: ReasoningModel | None = None, *, project: bool = False
) -> _ResponsesRequest | JSONResponse:
    """Check a Responses body. ``rules`` are the deployment's, when it is a reasoning model.

    ``project`` is set for a request sent to a project endpoint, which named a missing ``input`` differently.
    """
    supported = {
        "conversation",
        "input",
        "instructions",
        "max_output_tokens",
        "metadata",
        "model",
        "parallel_tool_calls",
        "previous_response_id",
        "reasoning",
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
        # Everything not listed is refused by name: background, include and prompt among them.
        if field not in supported:
            return wire.unsupported_parameter(field, body[field], model_inference=False)
    if "instructions" in body and not isinstance(body["instructions"], str):
        return wire.validation_error("'instructions' must be a string.", "instructions", model_inference=False)
    max_output_tokens = wire.positive_integer(body.get("max_output_tokens"), "max_output_tokens", model_inference=False)
    if isinstance(max_output_tokens, JSONResponse):
        return max_output_tokens
    for field in ("temperature", "top_p"):
        low, high = (0.0, 2.0) if field == "temperature" else (0.0, 1.0)
        value = wire.validate_range(body.get(field), field, low, high, model_inference=False)
        if isinstance(value, JSONResponse):
            return value
    for field in ("stream", "store"):
        if field in body and not isinstance(body[field], bool):
            return wire.validation_error(f"'{field}' must be a boolean.", field, model_inference=False)
    metadata = body.get("metadata", {})
    if not wire.is_metadata(metadata):
        return wire.validation_error(
            "'metadata' must be an object of string keys and values.", "metadata", model_inference=False
        )
    text_format: dict[str, Any] | None | JSONResponse = None
    if "text" in body:
        text = body["text"]
        if (
            not isinstance(text, dict)
            or set(text) - {"format", "verbosity"}
            or not isinstance(text.get("format"), dict)
        ):
            return wire.unsupported_parameter("text", text, model_inference=False)
        # The verbosity every reply reports is taken, so a client can send it back.
        if text.get("verbosity", engine.TEXT_VERBOSITY) != engine.TEXT_VERBOSITY:
            return wire.unsupported_parameter("text.verbosity", text["verbosity"], model_inference=False)
        text_format = wire.parse_format(text["format"], "text.format", nested=False)
        if isinstance(text_format, JSONResponse):
            return text_format
    truncation = body.get("truncation", "disabled")
    if truncation != "disabled":
        return wire.unsupported_parameter("truncation", truncation, model_inference=False)
    parsed_tools = wire.parse_tools(body, nested=False)
    if isinstance(parsed_tools, JSONResponse):
        return parsed_tools
    service_tier = wire.parse_service_tier(body)
    if isinstance(service_tier, JSONResponse):
        return service_tier
    reasoning = body.get("reasoning")
    if reasoning is None:
        reasoning = {}
    if not isinstance(reasoning, dict):
        return wire.validation_error("'reasoning' must be an object.", "reasoning", model_inference=False)
    reasoning_summary = None
    for field, value in reasoning.items():
        if rules is not None and (field, value) == ("summary", "auto"):
            # A live reasoning model took it, reported its own choice and, for a short prompt, summarised nothing.
            reasoning_summary = rules.auto_summary
            continue
        # summary, context and mode change what a real model returns; nothing here could honour
        # them. The values every reply reports are taken, so a client can send them back.
        if field != "effort" and value is not None and value != engine.REASONING_DEFAULTS.get(field):
            return wire.unsupported_parameter(f"reasoning.{field}", value, model_inference=False)
    reasoning_effort = wire.parse_reasoning_effort(reasoning.get("effort"), "reasoning.effort", chat=False)
    if isinstance(reasoning_effort, JSONResponse):
        return reasoning_effort
    previous = body.get("previous_response_id")
    if previous is not None and (not isinstance(previous, str) or not previous):
        return wire.validation_error(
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
        return wire.validation_error(
            "'conversation' must be a conversation id or an object with one.", "conversation", model_inference=False
        )
    if previous is not None and conversation is not None:
        return wire.validation_error(
            "Send 'previous_response_id' or 'conversation', not both.", "conversation", model_inference=False
        )
    if project and "input" not in body:
        return errors.project_missing_parameter("input")
    entries = response_input_entries(body.get("input"))
    if isinstance(entries, JSONResponse):
        return entries
    if all(message is None for _, message in entries):
        return errors.openai_error(400, "'input' needs an item other than reasoning.", param="input")
    return _ResponsesRequest(
        body=body,
        entries=entries,
        declared=parsed_tools[0],
        tool_choice=parsed_tools[1],
        text_format=text_format,
        service_tier=service_tier,
        reasoning_effort=reasoning_effort,
        reasoning_summary=reasoning_summary,
        previous_response_id=previous,
        conversation=conversation,
    )


@dataclass(frozen=True)
class _ResponsesWire:
    """The Responses surface as a generation wire format (see app/generation.py)."""

    request: _ResponsesRequest
    tool_call: ToolCall | None
    # ``estimate_tokens`` of the flattened prompt, counted from the context's size instead of its text.
    prompt_tokens: int | None = None

    def build(self, deployment: Deployment, messages: list[Any], prompt_text: str | None) -> dict[str, Any]:
        request, body = self.request, self.request.body
        text_format = body["text"]["format"] if "text" in body else None
        effort, spent = model_rules.effort_for(deployment, request.reasoning_effort, messages, self.tool_call)
        rules = model_rules.reasoning_model(deployment)
        # A reasoning model reports its own sampling defaults; any other reports what was sent.
        temperature, top_p = body.get("temperature"), body.get("top_p")
        if rules is not None:
            temperature = rules.temperature if temperature is None else temperature
            top_p = rules.top_p if top_p is None else top_p
        payload = engine.responses_payload(
            model=deployment.name,
            messages=messages,
            prompt_text=prompt_text,
            input_tokens=self.prompt_tokens,
            max_output_tokens=body.get("max_output_tokens"),
            instructions=body.get("instructions"),
            metadata=body.get("metadata", {}),
            temperature=temperature,
            top_p=top_p,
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
            reasoning_effort=effort,
            reasoning_summary=request.reasoning_summary,
            reasoning_spent=spent,
        )
        if request.service_tier is not None:
            payload["service_tier"] = tools.served_tier(request.service_tier)
        return payload

    def completion(self, payload: dict[str, Any]) -> str:
        return str(payload["output_text"])

    def refuse(
        self, deployment: Deployment, messages: list[Any], prompt_text: str, prompt: FilterOutcome
    ) -> dict[str, Any] | None:
        # Azure has already answered 200 and opened the stream when it checks the
        # prompt, so a blocked one streams a refusal. Without streaming it is a 400.
        if not self.request.body.get("stream", False):
            return None
        payload = replace(self, tool_call=None).build(deployment, messages, prompt_text)
        engine.refuse_response(payload)
        payload["store"] = False  # nothing about a blocked turn is kept
        payload["content_filters"] = [
            {
                "source_type": "prompt",
                "blocked": True,
                "content_filter_results": prompt.content_filter_result(include_jailbreak=True),
            }
        ]
        return payload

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
            # Only a message has text to block, and it is always the last item.
            payload["output"][-1]["content"][0]["text"] = ""
            payload["output_text"] = ""
            payload["status"] = "incomplete"
            payload["completed_at"] = None
            payload["output"][-1]["status"] = "incomplete"
            payload["incomplete_details"] = {"reason": "content_filter"}


def _stream(payload: dict[str, Any], headers: dict[str, str]) -> StreamingResponse:
    return StreamingResponse(
        wire.replay(engine.response_sse_chunks(payload)), media_type="text/event-stream", headers=headers
    )


async def run_responses(state: AppState, deployment: Deployment, request: Request) -> Response:
    body = await wire.read_json_body(request)
    if isinstance(body, JSONResponse):
        return body
    refused = model_rules.refuse_responses(deployment, body)
    if refused is not None:
        return refused
    project = errors.from_project(request)
    validated = _validate_responses_body(body, model_rules.reasoning_model(deployment), project=project)
    if isinstance(validated, JSONResponse):
        return validated
    stream = body.get("stream", False)

    # What came before this request: a stored response's turns, or a conversation's.
    before = EMPTY
    if validated.previous_response_id is not None:
        previous = state.responses.get(validated.previous_response_id)
        if previous is None:
            if project:
                return errors.project_invalid_payload(
                    f"Invalid previous_response_id '{validated.previous_response_id}'. The Agents Responses API"
                    " requires an ID returned by a previous Responses operation. See the Responses API"
                    " response-chaining documentation for your Azure cloud.",
                    "previous_response_id",
                )
            return errors.openai_error(
                400,
                f"Previous response with id '{validated.previous_response_id}' not found.",
                param="previous_response_id",
                code="previous_response_not_found",
            )
        before = previous.context
    elif validated.conversation is not None:
        found = state.conversations.context(validated.conversation)
        if found is None:
            return errors.conversation_not_found(validated.conversation)
        before = found
    input_items = [item for item, _ in validated.entries]
    asked = [message for _, message in validated.entries if message is not None]
    context = before.messages()
    context += asked
    # Instructions are for this turn only: in the prompt, never in what a later turn continues from.
    instructions = body.get("instructions")
    size = before.size.then(engine.PromptSize.of(asked))
    if isinstance(instructions, str):
        system = {"role": "system", "content": instructions}
        messages = [system, *context]
        size = engine.PromptSize.of([system]).then(size)
    else:
        messages = context
    mode, forced = validated.tool_choice
    tool_call = tools.decide_tool_call(
        validated.declared, mode, forced, context, triggers=state.config.simulation_triggers
    )

    headers = wire.base_headers()
    prompt_tokens = engine.tokens_for_length(size.stripped)
    generation = await generate(
        state, deployment, messages, _ResponsesWire(validated, tool_call, prompt_tokens), prompt_tokens=prompt_tokens
    )
    if generation.blocked is not None:
        refusal = generation.payload
        if refusal is None:
            return wire.prompt_blocked(request, generation.blocked, headers, responses=True)
        # Nothing is stored: the simulator keeps no record of a blocked turn.
        setattr(request.state, wire.PROMPT_BLOCKED, True)
        return _stream(refusal, headers)
    payload = generation.payload
    assert payload is not None
    wire.note_tokens(request, payload)
    output_entries = [_output_entry(item) for item in payload["output"]]
    if payload.get("store", True):
        said = [message for _, message in output_entries if message is not None]
        state.responses.put(payload, input_items, before.extend([*asked, *said]))
    if validated.conversation is not None:
        state.conversations.append(validated.conversation, [*validated.entries, *output_entries])
    if stream:
        return _stream(payload, headers)
    return JSONResponse(content=payload, headers=headers)
