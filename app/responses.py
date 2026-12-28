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
from starlette.responses import JSONResponse, Response

from app import engine, model_rules, refusals, tools, wire
from app.config import Deployment
from app.content_safety import FilterOutcome
from app.generation import generate
from app.model_rules import ReasoningModel
from app.refusals import Endpoint, Operation, Refusal
from app.response_store import EMPTY, Context
from app.state import AppState
from app.tools import FunctionTool, ToolCall
from app.wire import Answer

_INPUT_ROLES = {"assistant", "developer", "system", "user"}


def _text_of(content: Any, field: str, part_types: tuple[str, ...]) -> str:
    """The text of a Responses message's content: a string, or text parts of the given types."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        raise refusals.own_words("Responses message content must be text.", param=field)
    parts: list[str] = []
    for index, part in enumerate(content):
        if not isinstance(part, dict) or part.get("type") not in part_types:
            raise refusals.own_words(
                "Only text content is supported by the simulator.",
                param=f"{field}[{index}]",
                code="parameter_not_supported",
            )
        if not isinstance(part.get("text"), str):
            raise refusals.own_words("Responses text content requires a string 'text'.", param=f"{field}[{index}].text")
        parts.append(part["text"])
    return "".join(parts)


# An item and the chat message it stands for; None for a reasoning item, which stands for nothing.
Entry = tuple[dict[str, Any], dict[str, Any] | None]


def _input_entry(raw_item: Any, field: str) -> Entry:
    """One Responses input item as (the item as stored and listed, the chat message it stands for)."""
    if not isinstance(raw_item, dict):
        raise refusals.not_an_item(field, raw_item)
    kind = raw_item.get("type", "message")
    if kind == "function_call":
        call_id, name, arguments = raw_item.get("call_id"), raw_item.get("name"), raw_item.get("arguments")
        if not all(isinstance(value, str) and value for value in (call_id, name)) or not isinstance(arguments, str):
            raise refusals.own_words(f"'{field}' needs string 'call_id', 'name' and 'arguments'.", param=field)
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
            raise refusals.own_words(f"'{field}' needs string 'call_id' and 'output'.", param=field)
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
            raise refusals.own_words(f"'{field}' needs a string 'id'.", param=field)
        return dict(raw_item), None
    if kind != "message":
        raise refusals.own_words(
            "Only message, function_call, function_call_output and reasoning input items are supported by the simulator.",
            param=f"{field}.type",
            code="parameter_not_supported",
        )
    role = raw_item.get("role")
    if not isinstance(role, str) or role not in _INPUT_ROLES:
        raise refusals.own_words("Responses input messages must use a supported text role.", param="input")
    # A client may send an earlier answer back as input: its parts are output_text.
    part_type = "output_text" if role == "assistant" else "input_text"
    text = _text_of(raw_item.get("content"), f"{field}.content", (part_type, "input_text", "text"))
    item = {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "status": "completed",
        "role": role,
        "content": [{"type": part_type, "text": text}],
    }
    return item, {"role": role, "content": text}


def response_input_entries(raw_input: Any, field: str = "input") -> list[Entry] | Response:
    """``input_entries``, with a refusal returned as the account's Responses reply instead of raised.

    For a caller outside a request: tests/test_live_replies.py reads the refusal from it.
    """
    try:
        return input_entries(raw_input, field)
    except Refusal as refused:
        return refused.reply(Endpoint.ACCOUNT, Operation.RESPONSES)


def input_entries(raw_input: Any, field: str = "input") -> list[Entry]:
    """Responses ``input`` (or a conversation's ``items``) as entries, oldest first."""
    if isinstance(raw_input, str):
        raw_input = [{"type": "message", "role": "user", "content": raw_input}]
    if not isinstance(raw_input, list) or not raw_input:
        raise refusals.own_words(f"'{field}' is required (string or array).", param=field)
    entries: list[Entry] = []
    for index, raw_item in enumerate(raw_input):
        entry = _input_entry(raw_item, f"{field}[{index}]")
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
# Fields that say who is asking or what to cache alike, and the longest each may be. Nothing here depends on either,
# so they are only reported back.
LABEL_FIELDS = {"user": 64, "safety_identifier": 128, "prompt_cache_key": 64}
# What ``include`` can ask for that changes nothing: hosted tools and images, which no answer here has, and a
# reasoning item's encrypted content, which it has anyway, as live.
INCLUDED_NOTHING = (
    "code_interpreter_call.outputs",
    "computer_call_output.output.image_url",
    "file_search_call.results",
    "message.input_image.image_url",
    "reasoning.encrypted_content",
    "web_search_call.action.sources",
    "web_search_call.results",
)
# This would add what the simulator has no value for.
NOT_SIMULATED_INCLUDES = ("message.output_text.logprobs",)
# Every one, in the order live lists them.
INCLUDES = (
    "file_search_call.results",
    "web_search_call.results",
    "web_search_call.action.sources",
    "message.input_image.image_url",
    "computer_call_output.output.image_url",
    "code_interpreter_call.outputs",
    "reasoning.encrypted_content",
    "message.output_text.logprobs",
)
NO_INPUT = "One of \"input\" or \"previous_response_id\" or 'prompt' or 'conversation' must be provided."
# An id the service could have made. A project endpoint tells a malformed one from an unknown one.
_SERVICE_ID = r"_[0-9A-Za-z]{16,}"


def _check_input(body: dict[str, Any]) -> None:
    """Refuse an ``input`` that is absent, empty or of the wrong type, as live did on 15 December 2026."""
    if "input" not in body:
        raise refusals.azure_words(
            "Missing required parameter: 'input'.",
            param="input",
            code="missing_required_parameter",
        )
    raw = body["input"]
    if not isinstance(raw, str | list):
        raise refusals.wrong_input_type(raw)
    if not raw and body.get("previous_response_id") is None and body.get("conversation") is None:
        raise refusals.azure_words(NO_INPUT, code="missing_required_parameter")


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


def _check_include(raw: Any) -> None:
    """Refuse an ``include`` the simulator cannot honour."""
    if raw is None:
        return
    if not isinstance(raw, list):
        raise refusals.invalid("'include' must be an array of strings.", "include")
    for index, value in enumerate(raw):
        field = f"include[{index}]"
        if value in NOT_SIMULATED_INCLUDES:
            raise refusals.own_words(
                f"'{value}' in 'include' is not supported by the simulator.",
                param=field,
                code="parameter_not_supported",
            )
        if value not in INCLUDED_NOTHING:
            if not isinstance(value, str):
                raise refusals.invalid("'include' must be an array of strings.", field)
            raise refusals.invalid_value(value, INCLUDES, field)


def _check_text(text: Any) -> None:
    """Refuse a ``text`` whose own fields are wrong, naming the one at fault; the format is checked later."""
    if not isinstance(text, dict):
        raise refusals.invalid("'text' must be an object.", "text")
    for field in text:
        if field not in ("format", "verbosity"):
            raise refusals.unknown_field(f"text.{field}", text[field])
    # Reported back, and no answer here is longer or shorter for it.
    if text.get("verbosity") not in (None, *engine.TEXT_VERBOSITIES):
        raise refusals.invalid("'text.verbosity' must be 'low', 'medium' or 'high'.", "text.verbosity")


_RESPONSES_FIELDS = frozenset(
    {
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
)


def _check_fields(body: dict[str, Any]) -> None:
    for field in body:
        if field in NOT_SIMULATED_FIELDS:
            raise refusals.unsupported(field, body[field])
        if field not in _RESPONSES_FIELDS:
            raise refusals.unknown_field(field, body[field])


def _check_label(field: str, label: Any, longest: int) -> None:
    if label is None:
        return
    if not isinstance(label, str):
        raise refusals.wrong_type(field, label, "string")
    if len(label) > longest:
        raise refusals.azure_words(
            f"Invalid '{field}': string too long. Expected a string with maximum length {longest}, "
            f"but got a string with length {len(label)} instead.",
            param=field,
            code="string_above_max_length",
        )


def _check_scalars(body: dict[str, Any]) -> None:
    """Refuse a wrong instructions, token limit, sampling value, flag or label."""
    if "instructions" in body and not isinstance(body["instructions"], str):
        raise refusals.wrong_type("instructions", body["instructions"], "string")
    max_output_tokens = wire.positive_integer(body.get("max_output_tokens"), "max_output_tokens")
    if max_output_tokens is not None and max_output_tokens < MIN_OUTPUT_TOKENS:
        raise refusals.azure_words(
            f"Invalid 'max_output_tokens': integer below minimum value. Expected a value >= {MIN_OUTPUT_TOKENS}, "
            f"but got {max_output_tokens} instead.",
            param="max_output_tokens",
            code="integer_below_min_value",
        )
    wire.validate_range(body.get("temperature"), "temperature", 0.0, 2.0)
    wire.validate_range(body.get("top_p"), "top_p", 0.0, 1.0)
    for field in ("stream", "store"):
        if field in body and not isinstance(body[field], bool):
            raise refusals.wrong_type(field, body[field], "boolean")
    for field, longest in LABEL_FIELDS.items():
        _check_label(field, body.get(field), longest)


def _strict_unless_said(sent: Any, *, project: bool) -> Any:
    """Live held an open schema that did not say ``strict`` to the strict rules, where a tool is closed instead."""
    if isinstance(sent, dict) and sent.get("type") == "json_schema" and "strict" not in sent and not project:
        return {**sent, "strict": True}
    return sent


def _text_format(body: dict[str, Any], *, project: bool) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The body as it is reported back, and its checked ``text.format``."""
    if "text" not in body:
        return body, None
    text = body["text"]
    _check_text(text)
    sent = _strict_unless_said(text.get("format"), project=project)
    text_format = wire.parse_format(sent, "text.format", nested=False, project=project)
    if not (isinstance(sent, dict) and text_format is not None and "schema" in text_format and "schema" in sent):
        return body, text_format
    # Reported as it is held: a project endpoint may have closed it, and the account names a description.
    described = {} if project else {"description": None}
    held = {**described, **sent, "schema": text_format["schema"]}
    return {**body, "text": {**text, "format": held}}, text_format


def _check_truncation(truncation: Any) -> None:
    # Nothing here has a context window to run out of, so "auto" never drops a turn.
    if truncation in (None, "auto", "disabled"):
        return
    if not isinstance(truncation, str):
        raise refusals.invalid("'truncation' must be 'auto' or 'disabled'.", "truncation")
    raise refusals.invalid_value(truncation, ("auto", "disabled"), "truncation")


def _reasoning(raw: Any, rules: ReasoningModel | None, *, project: bool) -> tuple[str | None, str | None]:
    """The reasoning summary to report, and the effort asked for."""
    reasoning = {} if raw is None else raw
    if not isinstance(reasoning, dict):
        raise refusals.invalid("'reasoning' must be an object.", "reasoning")
    reasoning_summary = None
    for field, value in reasoning.items():
        if rules is not None and (field, value) == ("summary", "auto"):
            # A live reasoning model took it, reported its own choice and, for a short prompt, summarised nothing.
            reasoning_summary = rules.auto_summary
            continue
        # summary, context and mode change what a real model returns; nothing here could honour
        # them. The values every reply reports are taken, so a client can send them back.
        if field != "effort" and value is not None and value != engine.REASONING_DEFAULTS.get(field):
            raise refusals.unsupported(f"reasoning.{field}", value)
    effort = reasoning.get("effort")
    if project and effort is not None and effort not in PROJECT_EFFORTS:
        # ``max`` among them, which the account endpoint takes.
        raise refusals.unknown_project_effort()
    return reasoning_summary, wire.parse_reasoning_effort(effort, "reasoning.effort", chat=False)


def _conversation_id(body: dict[str, Any], *, project: bool) -> str | None:
    raw = body.get("conversation")
    conversation = raw.get("id") if isinstance(raw, dict) else raw
    if raw is not None and (not isinstance(conversation, str) or not conversation):
        raise refusals.invalid("'conversation' must be a conversation id or an object with one.", "conversation")
    if project and conversation is not None and re.fullmatch(f"conv{_SERVICE_ID}", conversation) is None:
        raise refusals.project_malformed_conversation(conversation)
    return conversation


def _thread_ids(body: dict[str, Any], *, project: bool) -> tuple[str | None, str | None]:
    """The previous response and the conversation a request continues, at most one of them."""
    previous = body.get("previous_response_id")
    if previous is not None and (not isinstance(previous, str) or not previous):
        raise refusals.invalid("'previous_response_id' must be a response id.", "previous_response_id")
    conversation = _conversation_id(body, project=project)
    if previous is not None and conversation is not None:
        # The doubled quotes and the cut name are the live message's own.
        raise refusals.azure_words(
            "Mutually exclusive parameters: ''. Ensure you are only providing one of: 'pre..._id' or 'conversation'.",
            code="mutually_exclusive_parameters",
        )
    return previous, conversation


def _validate_responses_body(
    body: dict[str, Any], rules: ReasoningModel | None = None, *, project: bool = False
) -> _ResponsesRequest:
    """Check a Responses body. ``rules`` are the deployment's, when it is a reasoning model.

    ``project`` is set for a request sent to a project endpoint, which named a missing ``input`` differently.
    """
    _check_fields(body)
    _check_scalars(body)
    _check_include(body.get("include"))
    if not wire.is_metadata(body.get("metadata", {})):
        raise refusals.invalid("'metadata' must be an object of string keys and values.", "metadata")
    body, text_format = _text_format(body, project=project)
    _check_truncation(body.get("truncation"))
    declared, tool_choice = wire.parse_tools(body, nested=False)
    if declared:
        reported, declared = _held_tools(body["tools"], declared, project=project)
        body = {**body, "tools": reported}
    service_tier = wire.parse_service_tier(body, chat=False)
    reasoning_summary, reasoning_effort = _reasoning(body.get("reasoning"), rules, project=project)
    previous, conversation = _thread_ids(body, project=project)
    _check_input(body)
    entries = input_entries(body.get("input"))
    if all(message is None for _, message in entries):
        raise refusals.own_words("'input' needs an item other than reasoning.", param="input")
    return _ResponsesRequest(
        body=body,
        entries=entries,
        declared=declared,
        tool_choice=tool_choice,
        text_format=text_format,
        service_tier=service_tier,
        reasoning_effort=reasoning_effort,
        reasoning_summary=reasoning_summary,
        previous_response_id=previous,
        conversation=conversation,
    )


@dataclass(frozen=True)
class _ResponsesWire:
    """Responses as a generation wire format (see app/generation.py)."""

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
            verbosity=body.get("text", {}).get("verbosity"),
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
            # Only a message has text to block, and it is always the last item. A reply that ends in a
            # call keeps it, as chat does, and one that is all reasoning has no status of its own to change.
            last = payload["output"][-1]
            if last["type"] == "message":
                last["content"][0]["text"] = ""
            payload["output_text"] = ""
            payload["status"] = "incomplete"
            payload["completed_at"] = None
            if last["type"] != "reasoning":
                last["status"] = "incomplete"
            payload["incomplete_details"] = {"reason": "content_filter"}


def _as_streamed(payload: dict[str, Any], body: dict[str, Any], *, project: bool) -> dict[str, Any]:
    """A project's stream reports no ``tool_choice`` the request did not make, with tools declared or without."""
    return {**payload, "tool_choice": None} if project and "tool_choice" not in body else payload


def _stream(payload: dict[str, Any]) -> wire.RenderedStream:
    return wire.RenderedStream(engine.response_sse_chunks(payload))


def _check_reasoning_items(state: AppState, entries: list[Entry], *, store: bool) -> None:
    """Refuse a reasoning item with an id this simulator never made, as live refused one.

    Live took its own item back without ``encrypted_content`` from a stored
    answer, an unstored one and through a project, each under a minute old
    (17 and 18 December 2026). An item with ``encrypted_content`` carries its
    own reasoning, which cannot be checked.
    """
    for item, _ in entries:
        sealed = item.get("encrypted_content")
        if (
            item["type"] != "reasoning"
            or (isinstance(sealed, str) and sealed)
            or item["id"] in state.reasoning_made
            or state.responses.has_output(item["id"])
        ):
            continue
        unstored = (
            " Items are not persisted when `store` is set to false. Try again with `store` set to true, or remove "
            "this item from your input."
        )
        raise refusals.azure_words(f"Item with id '{item['id']}' not found.{'' if store else unstored}", param="input")


def _refuse_previous(previous_response_id: str, *, project: bool) -> Refusal:
    """The refusal of a previous_response_id the store does not hold."""
    if project and re.fullmatch(f"resp{_SERVICE_ID}", previous_response_id) is None:
        return refusals.project_invalid_payload(
            f"Invalid previous_response_id '{previous_response_id}'. The Agents Responses API"
            " requires an ID returned by a previous Responses operation. See the Responses API"
            " response-chaining documentation for your Azure cloud.",
            "previous_response_id",
            numbered=True,
        )
    if not previous_response_id.startswith("resp"):
        return refusals.azure_words(
            f"Invalid 'previous_response_id': '{previous_response_id}'. Expected an ID that begins with 'resp'.",
            param="previous_response_id",
            code="invalid_value",
        )
    return refusals.azure_words(
        f"Previous response with id '{previous_response_id}' not found.",
        param="previous_response_id",
        code="previous_response_not_found",
    )


def _context_before(state: AppState, validated: _ResponsesRequest, *, project: bool) -> Context:
    if validated.previous_response_id is not None:
        previous = state.responses.get(validated.previous_response_id)
        if previous is None:
            raise _refuse_previous(validated.previous_response_id, project=project)
        return previous.context
    if validated.conversation is None:
        return EMPTY
    found = state.conversations.context(validated.conversation)
    if found is None:
        raise refusals.no_conversation_to_continue(validated.conversation)
    return found


async def run_responses(state: AppState, deployment: Deployment, request: Request, endpoint: Endpoint) -> Answer:
    body = await wire.read_json_body(request)
    project = endpoint is Endpoint.PROJECT
    model_rules.check_responses(deployment, body)
    validated = _validate_responses_body(body, model_rules.reasoning_model(deployment), project=project)
    _check_reasoning_items(state, validated.entries, store=body.get("store", True))
    stream = body.get("stream", False)

    # What came before this request: a stored response's turns, or a conversation's.
    before = _context_before(state, validated, project=project)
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

    prompt_tokens = engine.tokens_for_length(size.stripped)
    generation = await generate(
        state, deployment, messages, _ResponsesWire(validated, tool_call, prompt_tokens), prompt_tokens=prompt_tokens
    )
    if generation.blocked is not None:
        refusal = generation.payload
        if refusal is None:
            raise refusals.prompt_blocked(generation.blocked.content_filter_result(include_jailbreak=True))
        # Nothing is stored: the simulator keeps no record of a blocked turn.
        return Answer(_stream(_as_streamed(refusal, body, project=project)), blocked=True, streamed=True)
    payload = generation.payload
    assert payload is not None
    output_entries = [_output_entry(item) for item in payload["output"]]
    # Kept whether or not the answer is, so that the item can be sent back.
    state.reasoning_made.extend(item["id"] for item in payload["output"] if item["type"] == "reasoning")
    if payload.get("store", True):
        said = [message for _, message in output_entries if message is not None]
        state.responses.put(payload, input_items, before.extend([*asked, *said]))
    if validated.conversation is not None:
        state.conversations.append(validated.conversation, [*validated.entries, *output_entries])
    response = _stream(_as_streamed(payload, body, project=project)) if stream else JSONResponse(content=payload)
    return Answer(response, tokens=payload["usage"]["total_tokens"], streamed=stream)
