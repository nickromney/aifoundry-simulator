"""The Responses wire format: ``POST /openai/v1/responses``.

Validates a Responses body, turns its input items into chat messages (with the
turns of a previous response or a conversation in front), runs the shared
generation order in app/generation.py, and stores what a later request can
continue from. ``response_input_entries`` is also how the conversation routes
read items.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, replace
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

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
        call = ToolCall(call_id, name, arguments).chat_message_call()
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
        call = ToolCall(item["call_id"], item["name"], item["arguments"]).chat_message_call()
        return item, {"role": "assistant", "content": None, "tool_calls": [call]}
    return item, {"role": "assistant", "content": item["content"][0]["text"]}


def _filter_entry(source_type: str, blocked: bool, results: dict[str, Any]) -> dict[str, Any]:
    """One entry of Azure's ``content_filters`` extension to the Responses object."""
    return {"source_type": source_type, "blocked": blocked, "content_filter_results": results}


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


# Fields Azure's Responses API takes and the simulator does not. Any other unlisted field is one Azure refuses too.
NOT_SIMULATED_FIELDS = frozenset(
    "background context_management max_tool_calls moderation prompt prompt_cache_retention stream_options"
    " top_logprobs".split()
)
# Fields that say who is asking or what to cache alike. Nothing here depends on either, so they are only reported back.
LABEL_FIELDS = ("user", "safety_identifier", "prompt_cache_key")
# What ``include`` can ask for. These belong to hosted tools and images, which no answer here has, so asking adds nothing.
INCLUDED_NOTHING = (
    "code_interpreter_call.outputs",
    "computer_call_output.output.image_url",
    "file_search_call.results",
    "message.input_image.image_url",
    "web_search_call.action.sources",
    "web_search_call.results",
)
# These would add a field to a text answer, which the simulator has no value for.
NOT_SIMULATED_INCLUDES = ("message.output_text.logprobs", "reasoning.encrypted_content")
NO_INPUT = "One of \"input\" or \"previous_response_id\" or 'prompt' or 'conversation' must be provided."
# An id the service could have made. A project endpoint tells a malformed one from an unknown one.
_SERVICE_ID = r"_[0-9A-Za-z]{16,}"


def _missing_input(body: dict[str, Any], *, project: bool) -> JSONResponse | None:
    """The live refusals of 15 December 2026 for an ``input`` that is absent, empty or of the wrong type."""
    if "input" not in body:
        return errors.surface_error(
            400,
            "Missing required parameter: 'input'.",
            project=project,
            param="input",
            code="missing_required_parameter",
        )
    raw = body["input"]
    if not isinstance(raw, str | list):
        if project:
            return errors.project_invalid_payload("Required discriminator 'input' is missing or not a string", "input")
        return errors.openai_error(
            400,
            "Invalid type for 'input': expected one of a string or array of input items, "
            f"but got {wire.json_kind(raw)} instead.",
            param="input",
            code="invalid_type",
        )
    if not raw and body.get("previous_response_id") is None and body.get("conversation") is None:
        return errors.surface_error(400, NO_INPUT, project=project, code="missing_required_parameter")
    return None


# A project endpoint checks the effort itself, before the model does.
PROJECT_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
# The least a live Responses call took, recorded on 15 December 2026.
MIN_OUTPUT_TOKENS = 16


def _held_tools(
    raw_tools: list[dict[str, Any]], declared: list[FunctionTool], *, project: bool
) -> tuple[list[dict[str, Any]], list[FunctionTool]]:
    """The checked tools as the service reports and uses them, which is not always as they were sent.

    A tool that leaves ``strict`` out is made strict on the account endpoint,
    where its schema allows, and is not strict on a project endpoint.
    """
    reported, used = [], []
    for raw, tool in zip(raw_tools, declared, strict=True):
        strict, parameters = raw.get("strict") is True, tool.parameters
        if "strict" not in raw and not project and parameters is not None:
            closed = tools.strict_by_default(parameters)
            if closed is not None:
                strict, parameters = True, closed
        held = {"description": None, **raw, "parameters": parameters, "strict": strict}
        reported.append(held if project else {"output_schema": None, **held})
        used.append(replace(tool, parameters=parameters))
    return reported, used


def _check_include(raw: Any) -> JSONResponse | None:
    """The refusal for an ``include`` the simulator cannot honour, or None."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        return wire.validation_error("'include' must be an array of strings.", "include", model_inference=False)
    for index, value in enumerate(raw):
        field = f"include[{index}]"
        if value in NOT_SIMULATED_INCLUDES:
            return errors.openai_error(
                400,
                f"'{value}' in 'include' is not supported by the simulator.",
                param=field,
                code="parameter_not_supported",
            )
        if value not in INCLUDED_NOTHING:
            known = ", ".join(sorted((*INCLUDED_NOTHING, *NOT_SIMULATED_INCLUDES)))
            return wire.validation_error(f"'{field}' must be one of {known}.", field, model_inference=False)
    return None


def _check_text(text: Any, *, project: bool) -> JSONResponse | None:
    """The refusal for a ``text`` whose own fields are wrong, naming the one at fault; the format is checked later."""
    if not isinstance(text, dict):
        return wire.validation_error("'text' must be an object.", "text", model_inference=False)
    for field in text:
        if field not in ("format", "verbosity"):
            # Worded as live words an unknown field of the body itself; one in ``text`` was not recorded.
            return errors.surface_error(
                400,
                f"Unknown parameter: 'text.{field}'.",
                project=project,
                param=f"text.{field}",
                code="unknown_parameter",
            )
    # The verbosity every reply reports is taken, so a client can send it back.
    if text.get("verbosity") not in (None, engine.TEXT_VERBOSITY):
        return wire.unsupported_parameter("text.verbosity", text["verbosity"], model_inference=False)
    return None


def _validate_responses_body(  # noqa: C901 - one check per field
    body: dict[str, Any], rules: ReasoningModel | None = None, *, project: bool = False
) -> _ResponsesRequest | JSONResponse:
    """Check a Responses body. ``rules`` are the deployment's, when it is a reasoning model.

    ``project`` is set for a request sent to a project endpoint, which named a missing ``input`` differently.
    """
    supported = {
        *LABEL_FIELDS,
        "conversation",
        "include",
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
        if field in NOT_SIMULATED_FIELDS:
            return wire.unsupported_parameter(field, body[field], model_inference=False)
        if field not in supported:
            return errors.surface_error(
                400, f"Unknown parameter: '{field}'.", project=project, param=field, code="unknown_parameter"
            )
    if "instructions" in body and not isinstance(body["instructions"], str):
        return wire.validation_error("'instructions' must be a string.", "instructions", model_inference=False)
    max_output_tokens = wire.positive_integer(body.get("max_output_tokens"), "max_output_tokens", model_inference=False)
    if isinstance(max_output_tokens, JSONResponse):
        return max_output_tokens
    if max_output_tokens is not None and max_output_tokens < MIN_OUTPUT_TOKENS:
        return errors.openai_error(
            400,
            f"Invalid 'max_output_tokens': integer below minimum value. Expected a value >= {MIN_OUTPUT_TOKENS}, "
            f"but got {max_output_tokens} instead.",
            param="max_output_tokens",
            code="integer_below_min_value",
        )
    for field in ("temperature", "top_p"):
        low, high = (0.0, 2.0) if field == "temperature" else (0.0, 1.0)
        value = wire.validate_range(body.get(field), field, low, high, model_inference=False)
        if isinstance(value, JSONResponse):
            return value
    for field in ("stream", "store"):
        if field in body and not isinstance(body[field], bool):
            return wire.validation_error(f"'{field}' must be a boolean.", field, model_inference=False)
    for field in LABEL_FIELDS:
        if not isinstance(body.get(field), str | None):
            return wire.validation_error(f"'{field}' must be a string.", field, model_inference=False)
    refused_include = _check_include(body.get("include"))
    if refused_include is not None:
        return refused_include
    metadata = body.get("metadata", {})
    if not wire.is_metadata(metadata):
        return wire.validation_error(
            "'metadata' must be an object of string keys and values.", "metadata", model_inference=False
        )
    text_format: dict[str, Any] | None | JSONResponse = None
    if "text" in body:
        text = body["text"]
        refused_text = _check_text(text, project=project)
        if refused_text is not None:
            return refused_text
        sent = text.get("format")
        if isinstance(sent, dict) and sent.get("type") == "json_schema" and "strict" not in sent and not project:
            # Live held an open schema that did not say ``strict`` to the strict rules, where a tool is closed instead.
            sent = {**sent, "strict": True}
        text_format = wire.parse_format(sent, "text.format", nested=False, project=project)
        if isinstance(text_format, JSONResponse):
            return text_format
        if isinstance(sent, dict) and text_format is not None and "schema" in text_format and "schema" in sent:
            # Reported as it is held: a project endpoint may have closed it, and the account names a description.
            described = {} if project else {"description": None}
            held = {**described, **sent, "schema": text_format["schema"]}
            body = {**body, "text": {**text, "format": held}}
    # Nothing here has a context window to run out of, so "auto" never drops a turn.
    if body.get("truncation") not in (None, "auto", "disabled"):
        return wire.validation_error("'truncation' must be 'auto' or 'disabled'.", "truncation", model_inference=False)
    parsed_tools = wire.parse_tools(body, nested=False, project=project)
    if isinstance(parsed_tools, JSONResponse):
        return parsed_tools
    declared = parsed_tools[0]
    if declared:
        reported, declared = _held_tools(body["tools"], declared, project=project)
        body = {**body, "tools": reported}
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
    effort = reasoning.get("effort")
    if project and effort is not None and effort not in PROJECT_EFFORTS:
        # ``max`` among them, which the account endpoint takes.
        return errors.project_invalid_payload(
            "Required discriminator 'effort' is missing or not a string", "reasoning.effort"
        )
    reasoning_effort = wire.parse_reasoning_effort(effort, "reasoning.effort", chat=False)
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
    if project and conversation is not None and re.fullmatch(f"conv{_SERVICE_ID}", conversation) is None:
        return errors.project_malformed_conversation(conversation)
    if previous is not None and conversation is not None:
        # The doubled quotes and the cut name are the live message's own.
        return errors.surface_error(
            400,
            "Mutually exclusive parameters: ''. Ensure you are only providing one of: 'pre..._id' or 'conversation'.",
            project=project,
            code="mutually_exclusive_parameters",
        )
    refused = _missing_input(body, project=project)
    if refused is not None:
        return refused
    entries = response_input_entries(body.get("input"))
    if isinstance(entries, JSONResponse):
        return entries
    if all(message is None for _, message in entries):
        return errors.openai_error(400, "'input' needs an item other than reasoning.", param="input")
    return _ResponsesRequest(
        body=body,
        entries=entries,
        declared=declared,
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
        text_format = body.get("text", {}).get("format")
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
        payload.update({field: body[field] for field in (*LABEL_FIELDS, "truncation") if body.get(field) is not None})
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
            _filter_entry("prompt", True, prompt.content_filter_result(include_jailbreak=True))
        ]
        return payload

    def apply_filters(self, payload: dict[str, Any], prompt: FilterOutcome, output: FilterOutcome | None) -> None:
        # Azure's extension to the Responses object: one entry per checked text.
        # The documented example carries these three fields; the offsets and
        # ``task_adherence`` in Azure's schema are left out.
        payload["content_filters"] = [
            _filter_entry("prompt", False, prompt.content_filter_result(include_jailbreak=True))
        ]
        if output is not None:
            payload["content_filters"].append(
                _filter_entry("completion", output.blocked, output.content_filter_result(include_jailbreak=False))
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


def _as_streamed(payload: dict[str, Any], body: dict[str, Any], *, project: bool) -> dict[str, Any]:
    """A project's stream reports no ``tool_choice`` the request did not make, with tools declared or without."""
    return {**payload, "tool_choice": None} if project and "tool_choice" not in body else payload


def _stream(payload: dict[str, Any], headers: dict[str, str]) -> StreamingResponse:
    return StreamingResponse(
        wire.replay(engine.response_sse_chunks(payload)), media_type="text/event-stream", headers=headers
    )


def _unknown_reasoning(state: AppState, entries: list[Entry]) -> JSONResponse | None:
    """The simulator's refusal of a reasoning item it did not make, or None.

    Adapted: what live answers was not recorded, so this is not worded or
    coded as live's. Taking any id would let a client that replays the
    reasoning of unstored answers pass here. An item with
    ``encrypted_content`` carries its own reasoning, which cannot be checked.
    """
    for index, (item, _) in enumerate(entries):
        sealed = item.get("encrypted_content")
        if (
            item["type"] != "reasoning"
            or (isinstance(sealed, str) and sealed)
            or state.responses.has_output(item["id"])
        ):
            continue
        return errors.openai_error(
            400,
            f"The simulator has no reasoning item '{item['id']}': it is in no stored response, and it has no "
            "'encrypted_content'. Azure's own answer to this is not recorded.",
            param=f"input[{index}].id",
        )
    return None


async def run_responses(state: AppState, deployment: Deployment, request: Request) -> Response:
    body = await wire.read_json_body(request)
    if isinstance(body, JSONResponse):
        return body
    project = errors.from_project(request)
    refused = model_rules.refuse_responses(deployment, body, project=project)
    if refused is not None:
        return refused
    validated = _validate_responses_body(body, model_rules.reasoning_model(deployment), project=project)
    if isinstance(validated, JSONResponse):
        return validated
    unknown = _unknown_reasoning(state, validated.entries)
    if unknown is not None:
        return unknown
    stream = body.get("stream", False)

    # What came before this request: a stored response's turns, or a conversation's.
    before = EMPTY
    if validated.previous_response_id is not None:
        previous = state.responses.get(validated.previous_response_id)
        if previous is None:
            if project and re.fullmatch(f"resp{_SERVICE_ID}", validated.previous_response_id) is None:
                return errors.project_invalid_payload(
                    f"Invalid previous_response_id '{validated.previous_response_id}'. The Agents Responses API"
                    " requires an ID returned by a previous Responses operation. See the Responses API"
                    " response-chaining documentation for your Azure cloud.",
                    "previous_response_id",
                )
            if not validated.previous_response_id.startswith("resp"):
                return errors.openai_error(
                    400,
                    f"Invalid 'previous_response_id': '{validated.previous_response_id}'. "
                    "Expected an ID that begins with 'resp'.",
                    param="previous_response_id",
                    code="invalid_value",
                )
            return errors.surface_error(
                400,
                f"Previous response with id '{validated.previous_response_id}' not found.",
                project=project,
                param="previous_response_id",
                code="previous_response_not_found",
            )
        before = previous.context
    elif validated.conversation is not None:
        found = state.conversations.context(validated.conversation)
        if found is None:
            if project:
                return errors.surface_error(
                    400,
                    f"Conversation with id '{validated.conversation}' not found.",
                    project=True,
                    param="conversation",
                    code="conversation_not_found",
                )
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
        return _stream(_as_streamed(refusal, body, project=project), headers)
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
        return _stream(_as_streamed(payload, body, project=project), headers)
    return JSONResponse(content=payload, headers=headers)
