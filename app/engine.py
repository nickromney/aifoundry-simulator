"""Deterministic model engine.

Completions echo the prompt with real ``usage`` numbers so gateway policies
and client SDKs can count tokens locally; embeddings come from the
feature-hash embedder. Token counts use the same ~4-characters-per-token
heuristic the sibling APIM simulator documents: good enough to exercise
limit and metering behaviour, wrong for billing prediction.
"""

from __future__ import annotations

import base64
import json
import math
import struct
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from app.content_safety import rewrite_output_directives
from app.embeddings import embed_text
from app.tools import ToolCall

# What Azure streams in place of an answer when the prompt filter blocks the request.
REFUSAL = "I'm sorry, but I cannot assist with that request."

# What a live reply reports beside the effort when the request names neither.
REASONING_DEFAULTS = {"context": "all_turns", "mode": "standard", "summary": None}

# What the account endpoint's Responses reply reports for request fields the
# simulator does not take, and for a service tier or verbosity the request left out.
RESPONSE_DEFAULTS: dict[str, Any] = {
    "background": False,
    "frequency_penalty": 0.0,
    "presence_penalty": 0.0,
    "max_tool_calls": None,
    "moderation": None,
    "prompt_cache_key": None,
    "safety_identifier": None,
    "user": None,
    "top_logprobs": 0,
    "service_tier": "default",
}
TEXT_VERBOSITY = "medium"
TEXT_VERBOSITIES = ("low", "medium", "high")

# Reasoning tokens spent before the answer, by effort. A real model decides how
# long to think; fixed numbers keep usage and truncation predictable. "low" is
# in the range a live gpt-6.1-terra spent on one-line prompts (10 to 49 tokens).
REASONING_TOKENS = {"none": 0, "minimal": 16, "low": 48, "medium": 128, "high": 256, "xhigh": 512, "max": 1024}


def _spend_reasoning(effort: str | None, max_tokens: int | None) -> tuple[int, int | None]:
    """(reasoning tokens, the token limit left for the answer). 0 left means there is no answer."""
    wanted = REASONING_TOKENS[effort] if effort is not None else 0
    if max_tokens is None:
        return wanted, None
    spent = min(wanted, max_tokens)
    return spent, max_tokens - spent


def _within(tokens: int, limit: int | None) -> int:
    """``tokens``, or the limit when it is less: a call's name is never cut, and may alone be more than the limit."""
    return tokens if limit is None else min(tokens, limit)


def estimate_tokens(text: str) -> int:
    return tokens_for_length(len(text.strip()))


def tokens_for_length(stripped: int) -> int:
    """``estimate_tokens`` of a text that is ``stripped`` characters long once stripped."""
    if not stripped:
        return 0
    return max(1, math.ceil(stripped / 4))


def prompt_text_from_messages(messages: list[Any]) -> str:
    """Flatten a chat message list to one role-labelled text.

    Used both for token estimation and as the semantic-cache key text, so a
    changed system prompt produces a different cache position.
    """
    chunks: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role", "user"))
        content = message.get("content")
        if isinstance(content, str):
            chunks.append(f"{role}: {content}")
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chunks.append(f"{role}: {part['text']}")
                elif isinstance(part, str):
                    chunks.append(f"{role}: {part}")
    return "\n".join(chunks)


def prompt_characters(value: Any) -> int:
    """The characters of prompt text in a request field: strings, lists of them, and messages' or parts' text.

    A list counts the sum of its items, so a run of messages split anywhere
    counts the same as the two halves added up (``Context.characters()``).
    """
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


@dataclass(frozen=True, slots=True)
class PromptSize:
    """``len(prompt_text_from_messages(messages).strip())``, known without building the text.

    Every chunk of the flattened text is ``role: text``, and its ':' is not
    whitespace, so stripping reaches only into the first chunk's start and
    the last chunk's end. A run of messages is therefore summed up exactly by
    its chunk count, the chunks' total length, the first chunk's leading
    whitespace and the last chunk's trailing whitespace; two runs join with
    one newline between them. A text with no chunk is empty.
    """

    chunks: int = 0
    chars: int = 0
    lead: int = 0
    trail: int = 0

    @classmethod
    def of(cls, messages: Iterable[Any]) -> PromptSize:
        """The size of these messages, chunked exactly as ``prompt_text_from_messages`` chunks them."""
        size = cls()
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get("role", "user"))
            content = message.get("content")
            if isinstance(content, str):
                size = size.then(cls._chunk(role, content))
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        size = size.then(cls._chunk(role, part["text"]))
                    elif isinstance(part, str):
                        size = size.then(cls._chunk(role, part))
        return size

    @classmethod
    def _chunk(cls, role: str, text: str) -> PromptSize:
        """The size of the one chunk ``f"{role}: {text}"``."""
        kept = text.rstrip()
        # With nothing kept of the text, the space after the colon is trailing whitespace too.
        trail = len(text) - len(kept) + (0 if kept else 1)
        return cls(1, len(role) + 2 + len(text), len(role) - len(role.lstrip()), trail)

    def then(self, after: PromptSize) -> PromptSize:
        """The size of this run followed by ``after``."""
        if not after.chunks:
            return self
        if not self.chunks:
            return after
        return PromptSize(self.chunks + after.chunks, self.chars + after.chars, self.lead, after.trail)

    @property
    def stripped(self) -> int:
        """The flattened text's length once stripped."""
        if not self.chunks:
            return 0
        return self.chars + self.chunks - 1 - self.lead - self.trail


def last_user_message(messages: list[Any]) -> str:
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return prompt_text_from_messages([message])
    return ""


def _stop_sequences(stop: str | list[str] | None) -> tuple[str, ...]:
    if stop is None:
        return ()
    return (stop,) if isinstance(stop, str) else tuple(stop)


def completion_result(
    messages: list[Any],
    model: str,
    max_tokens: int | None,
    stop: str | list[str] | None = None,
) -> tuple[str, str]:
    # The completion echoes the prompt; output-side directives are rewritten to
    # the prompt-side form so any analyzer scores the completion as harmful.
    last = messages[-1] if messages else None
    if isinstance(last, dict) and last.get("role") == "tool":
        # The turn after a tool call: answer from the tool's result.
        content = last.get("content")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        result = rewrite_output_directives(str(content or "").strip())
        said = f'The tool returned: "{result}".'
    else:
        prompt = rewrite_output_directives(last_user_message(messages).strip()) or "(empty prompt)"
        said = f'You asked: "{prompt}".'
    text = (
        f"Simulated completion from '{model}'. {said} "
        "This deterministic reply exists so semantic caching and content safety can be exercised locally."
    )
    stop_positions = [text.find(sequence) for sequence in _stop_sequences(stop)]
    stop_at = min((position for position in stop_positions if position >= 0), default=-1)
    if stop_at >= 0 and (max_tokens is None or stop_at <= max_tokens * 4):
        return text[:stop_at], "stop"
    return _cut(text, max_tokens)


def _cut(text: str, max_tokens: int | None) -> tuple[str, str]:
    """``text`` within the token limit, and why it ended. Live cuts JSON mid-value too, strict or not."""
    if max_tokens is not None and len(text) > max_tokens * 4:
        return text[: max_tokens * 4], "length"
    return text, "stop"


def completion_text(
    messages: list[Any],
    model: str,
    max_tokens: int | None,
    stop: str | list[str] | None = None,
) -> str:
    return completion_result(messages, model, max_tokens, stop)[0]


def chat_completion_payload(
    *,
    model: str,
    messages: list[Any],
    max_tokens: int | None,
    stop: str | list[str] | None = None,
    tool_call: ToolCall | None = None,
    structured: str | None = None,
    prompt_text: str | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """``tool_call`` replaces the text with a function call; ``structured`` is the text, already JSON.

    Reasoning is spent first and counts towards ``max_tokens``: when it uses
    all of it the message is empty and the finish reason is ``length``.
    ``prompt_text`` is ``prompt_text_from_messages(messages)`` when the caller already has it.
    """
    prompt_tokens = estimate_tokens(prompt_text_from_messages(messages) if prompt_text is None else prompt_text)
    reasoning_tokens, answer_tokens = _spend_reasoning(reasoning_effort, max_tokens)
    message: dict[str, Any]
    if reasoning_tokens and answer_tokens == 0:
        message, finish_reason, completion_tokens = {"role": "assistant", "content": ""}, "length", 0
    elif tool_call is not None:
        tool_call, cut = tool_call.within(answer_tokens)
        message = {"role": "assistant", "content": None, "tool_calls": [tool_call.chat_message_call()]}
        finish_reason = "length" if cut else "tool_calls"
        completion_tokens = _within(estimate_tokens(tool_call.name + tool_call.arguments), answer_tokens)
    else:
        if structured is not None:
            completion, finish_reason = _cut(structured, answer_tokens)
        else:
            completion, finish_reason = completion_result(messages, model, answer_tokens, stop)
        message = {"role": "assistant", "content": completion}
        completion_tokens = estimate_tokens(completion)
    completion_tokens += reasoning_tokens
    # A live chat completion on 11 December 2026 carried these on every message and usage.
    message = {**message, "refusal": None, "annotations": []}
    usage: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "prompt_tokens_details": {"audio_tokens": 0, "cached_tokens": 0},
        "completion_tokens_details": {
            "accepted_prediction_tokens": 0,
            "audio_tokens": 0,
            "reasoning_tokens": reasoning_tokens,
            "rejected_prediction_tokens": 0,
        },
    }
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "system_fingerprint": "fp_aifoundry_simulator",
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": finish_reason,
                "logprobs": None,
            }
        ],
        "usage": usage,
    }


def responses_payload(
    *,
    model: str,
    messages: list[Any],
    max_output_tokens: int | None,
    instructions: str | None = None,
    metadata: dict[str, str] | None = None,
    previous_response_id: str | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    store: bool = True,
    tool_call: ToolCall | None = None,
    structured: str | None = None,
    text_format: dict[str, Any] | None = None,
    verbosity: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    parallel_tool_calls: bool = True,
    conversation: str | None = None,
    prompt_text: str | None = None,
    input_tokens: int | None = None,
    reasoning_effort: str | None = None,
    reasoning_summary: str | None = None,
    reasoning_spent: bool = True,
) -> dict[str, Any]:
    """``tool_call`` makes the output a ``function_call`` item; ``structured`` is the text, already JSON.

    With a ``reasoning_effort`` the output starts with a ``reasoning`` item,
    and holds nothing else when reasoning used all of ``max_output_tokens``.
    ``reasoning_summary`` is only reported: the item's summary stays empty.
    ``reasoning_spent`` false reports the effort and spends none of it, as a
    model does when it applies its default effort to a prompt that needs no thought.
    ``input_tokens`` is the prompt's estimate when the caller counted it without
    flattening ``messages``; ``prompt_text``, when given, is counted instead.
    """
    if prompt_text is not None:
        input_tokens = estimate_tokens(prompt_text)
    elif input_tokens is None:
        input_tokens = estimate_tokens(prompt_text_from_messages(messages))
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(time.time())
    reasoning_tokens, answer_tokens = _spend_reasoning(reasoning_effort if reasoning_spent else None, max_output_tokens)
    output: list[dict[str, Any]] = []
    if reasoning_tokens:
        # Every live item held its reasoning encrypted, asked for or not. Here that is only letters.
        sealed = f"simulated-{uuid.uuid4().hex}"
        item = {"id": f"rs_{uuid.uuid4().hex[:24]}", "type": "reasoning", "summary": [], "content": []}
        output.append({**item, "encrypted_content": sealed})
    if reasoning_tokens and answer_tokens == 0:
        completion, status, output_tokens = "", "incomplete", 0
    elif tool_call is not None:
        tool_call, cut = tool_call.within(answer_tokens)
        completion, status = "", "incomplete" if cut else "completed"
        output_tokens = _within(estimate_tokens(tool_call.name + tool_call.arguments), answer_tokens)
        output.append(
            {
                "type": "function_call",
                "id": f"fc_{uuid.uuid4().hex[:24]}",
                "call_id": tool_call.call_id,
                "name": tool_call.name,
                "arguments": tool_call.arguments,
                "status": status,
            }
        )
    else:
        if structured is not None:
            completion, finish_reason = _cut(structured, answer_tokens)
        else:
            completion, finish_reason = completion_result(messages, model, answer_tokens)
        output_tokens = estimate_tokens(completion)
        status = "incomplete" if finish_reason == "length" else "completed"
        output.append(
            {
                "type": "message",
                "id": f"msg_{uuid.uuid4().hex[:24]}",
                "status": status,
                "role": "assistant",
                "content": [{"type": "output_text", "text": completion, "annotations": [], "logprobs": []}],
            }
        )
    output_tokens += reasoning_tokens
    return {
        **RESPONSE_DEFAULTS,
        "id": response_id,
        "object": "response",
        "created_at": created_at,
        "completed_at": created_at if status == "completed" else None,
        "error": None,
        "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
        "instructions": instructions,
        "metadata": metadata or {},
        "max_output_tokens": max_output_tokens,
        "model": model,
        "output_text": completion,
        "parallel_tool_calls": parallel_tool_calls,
        "previous_response_id": previous_response_id,
        "conversation": {"id": conversation} if conversation is not None else None,
        "reasoning": None
        if reasoning_effort is None
        else {"effort": reasoning_effort, **REASONING_DEFAULTS, "summary": reasoning_summary},
        "status": status,
        "store": store,
        "output": output,
        "temperature": temperature,
        "text": {"format": text_format or {"type": "text"}, "verbosity": verbosity or TEXT_VERBOSITY},
        # Live reports "auto" when the request names no choice, with tools or without.
        "tool_choice": tool_choice if tool_choice is not None else "auto",
        "tools": tools or [],
        "top_p": top_p,
        "truncation": "disabled",
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": reasoning_tokens},
        },
    }


def refuse_response(payload: dict[str, Any]) -> None:
    """Turn a response into the one Azure streams when the prompt is blocked: a refusal that used no tokens."""
    payload["output"] = [
        {
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:24]}",
            "status": "incomplete",
            "role": "assistant",
            "content": [{"type": "output_text", "text": REFUSAL, "annotations": [], "logprobs": []}],
        }
    ]
    payload["output_text"] = REFUSAL
    payload["status"] = "incomplete"
    payload["completed_at"] = None
    payload["incomplete_details"] = {"reason": "content_filter"}
    payload["usage"] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
        "output_tokens_details": {"reasoning_tokens": 0},
    }


def embeddings_payload(
    *,
    model: str,
    inputs: list[str],
    dimensions: int,
    encoding_format: str,
) -> dict[str, Any]:
    data: list[dict[str, Any]] = []
    total_tokens = 0
    for index, text in enumerate(inputs):
        vector = embed_text(text, dimensions)
        total_tokens += estimate_tokens(text)
        if encoding_format == "base64":
            packed = struct.pack(f"<{len(vector)}f", *vector)
            embedding: Any = base64.b64encode(packed).decode("ascii")
        else:
            embedding = vector
        data.append({"object": "embedding", "index": index, "embedding": embedding})
    return {
        "object": "list",
        "model": model,
        "data": data,
        "usage": {"prompt_tokens": total_tokens, "total_tokens": total_tokens},
    }


def _pieces(text: str, n: int) -> list[str]:
    """``text`` cut into slices of len(text) // n characters (at least one), as a stream sends it; none when empty."""
    size = max(1, len(text) // n)
    return [text[i : i + size] for i in range(0, len(text), size)]


def sse_chunks(payload: dict[str, Any], *, include_usage: bool) -> list[str]:
    """Replay a full chat completion payload as OpenAI-shaped SSE chunks.

    Used for live streamed responses and for replaying semantic-cache hits
    to streaming clients.
    """
    message = payload["choices"][0]["message"]
    base = {
        "id": payload["id"],
        "object": "chat.completion.chunk",
        "created": payload["created"],
        "model": payload["model"],
    }
    if "service_tier" in payload:
        base["service_tier"] = payload["service_tier"]
    # As a live stream sent them on 11 December 2026: the prompt's verdict first, in a chunk
    # of its own with no id, then every choice with logprobs and, when content safety ran,
    # an empty content_filter_results. The opening delta carries the role, and a call's id and name.
    filtered = "content_filter_results" in payload["choices"][0]
    opening: dict[str, Any] = {"role": "assistant", "content": "", "refusal": None}
    deltas: list[dict[str, Any]]
    if message.get("tool_calls"):
        call = message["tool_calls"][0]
        arguments = call["function"]["arguments"]
        halves = _pieces(arguments, 2)
        named = {**call, "index": 0, "function": {"name": call["function"]["name"], "arguments": ""}}
        opening = {**opening, "content": None, "tool_calls": [named]}
        deltas = [{"tool_calls": [{"index": 0, "function": {"arguments": piece}}]} for piece in halves]
    else:
        deltas = [{"content": piece} for piece in _pieces(message["content"], 3)]
    finish_reason = payload["choices"][0].get("finish_reason", "stop")

    def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
        choice: dict[str, Any] = {"index": 0, "delta": delta, "finish_reason": finish, "logprobs": None}
        if filtered:
            choice["content_filter_results"] = {}
        return {**base, "system_fingerprint": payload.get("system_fingerprint"), "choices": [choice], "usage": None}

    chunks: list[dict[str, Any]] = []
    if "prompt_filter_results" in payload:
        chunks.append(
            {
                "choices": [],
                "created": 0,
                "id": "",
                "model": "",
                "object": "",
                "prompt_filter_results": payload["prompt_filter_results"],
            }
        )
    chunks.append(chunk(opening))
    chunks.extend(chunk(delta) for delta in deltas)
    chunks.append(chunk({}, finish_reason))
    if include_usage:
        chunks.append(
            {
                **base,
                "system_fingerprint": payload.get("system_fingerprint"),
                "choices": [],
                "usage": payload["usage"],
            }
        )
    return [f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n" for chunk in chunks] + ["data: [DONE]\n\n"]


def _response_event(event_type: str, sequence_number: int, **payload: Any) -> str:
    body = {"type": event_type, "sequence_number": sequence_number, **payload}
    encoded = json.dumps(body, separators=(",", ":"))
    return f"event: {event_type}\ndata: {encoded}\n\n"


def _function_call_events(item: dict[str, Any], index: int) -> list[tuple[str, dict[str, Any]]]:
    """A function call: the item, its arguments in pieces, the item again."""
    arguments = item["arguments"]
    halves = _pieces(arguments, 2)
    place = {"item_id": item["id"], "output_index": index}
    return [
        (
            "response.output_item.added",
            {"output_index": index, "item": {**item, "arguments": "", "status": "in_progress"}},
        ),
        *(("response.function_call_arguments.delta", {**place, "delta": piece}) for piece in halves),
        ("response.function_call_arguments.done", {**place, "name": item["name"], "arguments": arguments}),
        ("response.output_item.done", {"output_index": index, "item": item}),
    ]


def _message_events(item: dict[str, Any], index: int) -> list[tuple[str, dict[str, Any]]]:
    """A text message: the item, its one content part, the text in pieces, then each again when done."""
    part = item["content"][0]
    text = part["text"]
    thirds = _pieces(text, 3)
    place = {"output_index": index, "content_index": 0, "item_id": item["id"]}
    return [
        (
            "response.output_item.added",
            {"output_index": index, "item": {**item, "status": "in_progress", "content": []}},
        ),
        ("response.content_part.added", {**place, "part": {**part, "text": ""}}),
        *(("response.output_text.delta", {**place, "delta": piece, "logprobs": []}) for piece in thirds),
        ("response.output_text.done", {**place, "text": text, "logprobs": []}),
        ("response.content_part.done", {**place, "part": part}),
        ("response.output_item.done", {"output_index": index, "item": item}),
    ]


def _output_item_events(item: dict[str, Any], index: int) -> list[tuple[str, dict[str, Any]]]:
    if item["type"] == "function_call":
        return _function_call_events(item, index)
    if item["type"] == "reasoning":
        # The API never sends the reasoning itself, so the item only opens and closes.
        return [(f"response.output_item.{step}", {"output_index": index, "item": item}) for step in ("added", "done")]
    return _message_events(item, index)


def response_sse_chunks(payload: dict[str, Any]) -> list[str]:
    """Emit the Responses streaming event family for text, function calls and reasoning items.

    Background work and multimodal events are deliberately absent: those are
    separate agent/runtime products, not model serving. The event names and
    the fields used by text clients follow the Responses contract.
    """
    in_progress = {
        **payload,
        "status": "in_progress",
        "completed_at": None,
        "incomplete_details": None,
        "output": [],
        "output_text": None,
        "usage": None,
    }
    if "content_filters" in payload:
        in_progress["content_filters"] = None  # the verdicts come with the last event
    events: list[tuple[str, dict[str, Any]]] = [
        ("response.created", {"response": in_progress}),
        ("response.in_progress", {"response": in_progress}),
    ]
    for index, item in enumerate(payload["output"]):
        events.extend(_output_item_events(item, index))
    final_event = "response.incomplete" if payload["status"] == "incomplete" else "response.completed"
    events.append((final_event, {"response": payload}))
    return [_response_event(event_type, number, **body) for number, (event_type, body) in enumerate(events)]
