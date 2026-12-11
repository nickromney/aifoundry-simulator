"""In-memory storage for the model-serving Responses surface.

Azure's Responses API has a small resource lifecycle even when response
generation itself is synchronous: callers can retrieve a response, list its
input items, delete it, or continue from it with ``previous_response_id``.
Conversations are the named form of the same thing: a list of items that
responses read and append to. The simulator keeps both in memory so it can
exercise client and gateway behaviour; nothing here is durable, and no agent
runs on top of it.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class StoredResponse:
    payload: dict[str, Any]
    input_items: list[dict[str, Any]]
    # Every chat message that led to this response, and its answer: what a
    # response chained to this one starts from. Instructions are not in it.
    # The message objects are shared with the responses before and after this
    # one in the chain and with the conversation, never copied, so a chain of
    # N turns holds N messages rather than N squared. Nothing may change one.
    context: tuple[dict[str, Any], ...] = ()


class ResponseStore:
    """Thread-safe process-local response records."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._responses: dict[str, StoredResponse] = {}

    def put(
        self,
        payload: dict[str, Any],
        input_items: list[dict[str, Any]],
        context: Sequence[dict[str, Any]] = (),
    ) -> None:
        """Store a response. ``context`` messages are kept as given, not copied: the caller gives them up."""
        with self._lock:
            self._responses[str(payload["id"])] = StoredResponse(
                payload=dict(payload),
                input_items=[dict(item) for item in input_items],
                context=tuple(context),
            )

    def get(self, response_id: str) -> StoredResponse | None:
        with self._lock:
            record = self._responses.get(response_id)
            if record is None:
                return None
            return StoredResponse(
                payload=dict(record.payload),
                input_items=[dict(item) for item in record.input_items],
                context=record.context,
            )

    def delete(self, response_id: str) -> bool:
        with self._lock:
            return self._responses.pop(response_id, None) is not None

    def count(self) -> int:
        with self._lock:
            return len(self._responses)


# The message is None for an item that says nothing to the model: reasoning.
Entries = list[tuple[dict[str, Any], dict[str, Any] | None]]


@dataclass
class _Conversation:
    resource: dict[str, Any]
    # (item as listed, the chat message it stands for), oldest first.
    entries: Entries = field(default_factory=list)


def _copy(resource: dict[str, Any]) -> dict[str, Any]:
    """A conversation resource a caller may change: ``metadata`` is its only nested value."""
    return {**resource, "metadata": dict(resource["metadata"])}


class ConversationStore:
    """Thread-safe process-local conversations for ``/openai/v1/conversations``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conversations: dict[str, _Conversation] = {}

    def create(self, metadata: dict[str, str], entries: Entries) -> dict[str, Any]:
        resource = {
            "id": f"conv_{uuid.uuid4().hex[:24]}",
            "object": "conversation",
            "created_at": int(time.time()),
            "metadata": dict(metadata),
        }
        with self._lock:
            self._conversations[resource["id"]] = _Conversation(resource=resource, entries=list(entries))
        return _copy(resource)

    def get(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            found = self._conversations.get(conversation_id)
            return None if found is None else _copy(found.resource)

    def set_metadata(self, conversation_id: str, metadata: dict[str, str]) -> dict[str, Any] | None:
        with self._lock:
            found = self._conversations.get(conversation_id)
            if found is None:
                return None
            found.resource["metadata"] = dict(metadata)
            return _copy(found.resource)

    def delete(self, conversation_id: str) -> bool:
        with self._lock:
            return self._conversations.pop(conversation_id, None) is not None

    def items(self, conversation_id: str) -> list[dict[str, Any]] | None:
        """The conversation's items, oldest first."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            return None if found is None else [dict(item) for item, _ in found.entries]

    def messages(self, conversation_id: str) -> list[dict[str, Any]] | None:
        """The chat messages the items stand for, oldest first. The list is new; the messages are the stored ones."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            return None if found is None else [message for _, message in found.entries if message is not None]

    def append(self, conversation_id: str, entries: Entries) -> bool:
        with self._lock:
            found = self._conversations.get(conversation_id)
            if found is None:
                return False
            found.entries.extend(entries)
            return True

    def delete_item(self, conversation_id: str, item_id: str) -> dict[str, Any] | None:
        """The conversation after the delete, or None when it or the item is missing."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            if found is None:
                return None
            kept = [entry for entry in found.entries if entry[0].get("id") != item_id]
            if len(kept) == len(found.entries):
                return None
            found.entries = kept
            return _copy(found.resource)
