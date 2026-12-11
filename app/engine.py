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
from typing import Any

from app.content_safety import rewrite_output_directives
from app.embeddings import embed_text
from app.tools import ToolCall


def estimate_tokens(text: str) -> int:
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, math.ceil(len(stripped) / 4))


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
) -> dict[str, Any]:
    """``tool_call`` replaces the text with a function call; ``structured`` is the text, already JSON.

    ``prompt_text`` is ``prompt_text_from_messages(messages)`` when the caller already has it.
    """
    prompt_tokens = estimate_tokens(prompt_text_from_messages(messages) if prompt_text is None else prompt_text)
    message: dict[str, Any]
    if tool_call is not None:
        message = {"role": "assistant", "content": None, "tool_calls": [tool_call.chat_message_call()]}
        finish_reason = "tool_calls"
        completion_tokens = estimate_tokens(tool_call.name + tool_call.arguments)
    else:
        if structured is not None:
            completion, finish_reason = structured, "stop"
        else:
            completion, finish_reason = completion_result(messages, model, max_tokens, stop)
        message = {"role": "assistant", "content": completion}
        completion_tokens = estimate_tokens(completion)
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
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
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
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    parallel_tool_calls: bool = True,
    conversation: str | None = None,
    prompt_text: str | None = None,
) -> dict[str, Any]:
    """``tool_call`` makes the output a ``function_call`` item; ``structured`` is the text, already JSON."""
    input_tokens = estimate_tokens(prompt_text_from_messages(messages) if prompt_text is None else prompt_text)
    response_id = f"resp_{uuid.uuid4().hex[:24]}"
    created_at = int(time.time())
    output_item: dict[str, Any]
    if tool_call is not None:
        completion, status = "", "completed"
        output_tokens = estimate_tokens(tool_call.name + tool_call.arguments)
        output_item = {
            "type": "function_call",
            "id": f"fc_{uuid.uuid4().hex[:24]}",
            "call_id": tool_call.call_id,
            "name": tool_call.name,
            "arguments": tool_call.arguments,
            "status": "completed",
        }
    else:
        if structured is not None:
            completion, finish_reason = structured, "stop"
        else:
            completion, finish_reason = completion_result(messages, model, max_output_tokens)
        output_tokens = estimate_tokens(completion)
        status = "incomplete" if finish_reason == "length" else "completed"
        output_item = {
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:24]}",
            "status": status,
            "role": "assistant",
            "content": [{"type": "output_text", "text": completion, "annotations": []}],
        }
    return {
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
        "reasoning": None,
        "status": status,
        "store": store,
        "output": [output_item],
        "temperature": temperature,
        "text": {"format": text_format or {"type": "text"}},
        "tool_choice": tool_choice if tool_choice is not None else ("auto" if tools else "none"),
        "tools": tools or [],
        "top_p": top_p,
        "truncation": "disabled",
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        },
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
        "id": f"embd-{uuid.uuid4().hex[:24]}",
        "object": "list",
        "model": model,
        "data": data,
        "usage": {"prompt_tokens": total_tokens, "total_tokens": total_tokens},
    }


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
    deltas: list[dict[str, Any]]
    if message.get("tool_calls"):
        # A call arrives as its id and name, then its arguments in pieces.
        call = message["tool_calls"][0]
        arguments = call["function"]["arguments"]
        half = max(1, len(arguments) // 2)
        opening = {**call, "index": 0, "function": {"name": call["function"]["name"], "arguments": ""}}
        deltas = [{"tool_calls": [opening]}]
        deltas.extend(
            {"tool_calls": [{"index": 0, "function": {"arguments": arguments[i : i + half]}}]}
            for i in range(0, len(arguments), half)
        )
    else:
        completion = message["content"]
        thirds = max(1, len(completion) // 3)
        pieces = [completion[i : i + thirds] for i in range(0, len(completion), thirds)] or [""]
        deltas = [{"content": piece} for piece in pieces]
    finish_reason = payload["choices"][0].get("finish_reason", "stop")
    chunks: list[dict[str, Any]] = [
        {
            **base,
            "system_fingerprint": payload.get("system_fingerprint"),
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": None}, "finish_reason": None}]
            if message.get("tool_calls")
            else [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
            "usage": None,
        }
    ]
    chunks.extend(
        {
            **base,
            "system_fingerprint": payload.get("system_fingerprint"),
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            "usage": None,
        }
        for delta in deltas
    )
    chunks.append(
        {
            **base,
            "system_fingerprint": payload.get("system_fingerprint"),
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
            "usage": None,
        }
    )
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


def _function_call_events(payload: dict[str, Any], item: dict[str, Any]) -> list[str]:
    """The Responses events for a function call: the item, its arguments in pieces, the item again."""
    in_progress = {**payload, "status": "in_progress", "completed_at": None, "output": [], "usage": None}
    in_progress["output_text"] = None
    arguments = item["arguments"]
    half = max(1, len(arguments) // 2)
    pieces = [arguments[i : i + half] for i in range(0, len(arguments), half)]
    events = [
        _response_event("response.created", 0, response=in_progress),
        _response_event("response.in_progress", 1, response=in_progress),
        _response_event(
            "response.output_item.added", 2, output_index=0, item={**item, "arguments": "", "status": "in_progress"}
        ),
    ]
    for piece in pieces:
        events.append(
            _response_event(
                "response.function_call_arguments.delta",
                len(events),
                item_id=item["id"],
                output_index=0,
                delta=piece,
            )
        )
    events.append(
        _response_event(
            "response.function_call_arguments.done",
            len(events),
            item_id=item["id"],
            output_index=0,
            name=item["name"],
            arguments=arguments,
        )
    )
    events.append(_response_event("response.output_item.done", len(events), output_index=0, item=item))
    events.append(_response_event("response.completed", len(events), response=payload))
    return events


def response_sse_chunks(payload: dict[str, Any]) -> list[str]:
    """Emit the text-only Responses streaming event family.

    Tools, background work, and multimodal events are deliberately absent:
    those are separate agent/runtime products, not model serving.  The event
    names and the fields used by text clients follow the Responses contract.
    """
    output_item = payload["output"][0]
    if output_item["type"] == "function_call":
        return _function_call_events(payload, output_item)
    part = output_item["content"][0]
    text_value = part["text"]
    in_progress = dict(payload)
    in_progress.update(
        {
            "status": "in_progress",
            "completed_at": None,
            "incomplete_details": None,
            "output": [],
            "output_text": None,
            "usage": None,
        }
    )
    part_in_progress = {**part, "text": ""}
    item_in_progress = dict(output_item)
    item_in_progress["status"] = "in_progress"
    item_in_progress["content"] = []
    events = [_response_event("response.created", 0, response=in_progress)]
    events.append(_response_event("response.in_progress", 1, response=in_progress))
    events.append(_response_event("response.output_item.added", 2, output_index=0, item=item_in_progress))
    events.append(
        _response_event(
            "response.content_part.added",
            3,
            output_index=0,
            content_index=0,
            item_id=output_item["id"],
            part=part_in_progress,
        )
    )
    pieces = [
        text_value[i : i + max(1, len(text_value) // 3)]
        for i in range(0, len(text_value), max(1, len(text_value) // 3))
    ]
    for offset, piece in enumerate(pieces, start=3):
        events.append(
            _response_event(
                "response.output_text.delta",
                offset + 1,
                output_index=0,
                content_index=0,
                item_id=output_item["id"],
                delta=piece,
                logprobs=[],
            )
        )
    next_sequence = 4 + len(pieces)
    events.append(
        _response_event(
            "response.output_text.done",
            next_sequence,
            output_index=0,
            content_index=0,
            item_id=output_item["id"],
            text=text_value,
            logprobs=[],
        )
    )
    events.append(
        _response_event(
            "response.content_part.done",
            next_sequence + 1,
            output_index=0,
            content_index=0,
            item_id=output_item["id"],
            part=part,
        )
    )
    events.append(_response_event("response.output_item.done", next_sequence + 2, output_index=0, item=output_item))
    final_event = "response.incomplete" if payload["status"] == "incomplete" else "response.completed"
    events.append(_response_event(final_event, next_sequence + 3, response=payload))
    return events
