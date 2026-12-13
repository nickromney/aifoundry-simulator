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
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import chain
from typing import Any

from app.engine import PromptSize


@dataclass(frozen=True)
class Page:
    """One page of a list: copies of the items returned, and whether more lie beyond them."""

    data: list[dict[str, Any]]
    has_more: bool = False
    # The cursor parameter ("after" or "before") whose item was not in the list.
    missing: str | None = None


def _itself(item: Any) -> Any:
    return item


def page_of[T](
    entries: Sequence[T],
    item_of: Callable[[T], dict[str, Any]] = _itself,
    *,
    limit: int,
    order: str,
    after: str | None = None,
    before: str | None = None,
) -> Page:
    """A page of ``entries`` read in ``order`` ("asc" is as stored), copying only the items returned.

    ``after`` and ``before`` name items by ID; each is found by scanning in the
    requested order, so with repeated IDs the first one met is the cursor. The
    page holds up to ``limit`` items following ``after``, or, given only
    ``before``, the ``limit`` items nearest it, still in the requested order.
    """
    count = len(entries)

    def at(position: int) -> dict[str, Any]:
        return item_of(entries[position if order == "asc" else count - 1 - position])

    def find(cursor: str) -> int | None:
        return next((position for position in range(count) if at(position)["id"] == cursor), None)

    start, stop = 0, count
    if after is not None:
        found = find(after)
        if found is None:
            return Page([], missing="after")
        start = found + 1
    if before is not None:
        found = find(before)
        if found is None:
            return Page([], missing="before")
        stop = found
    first = max(0, stop - limit) if after is None and before is not None else start
    return Page(
        [dict(at(position)) for position in range(first, min(stop, first + limit))],
        has_more=stop - start > limit,
    )


class Context:
    """An immutable run of chat messages: everything in ``parent``, then ``turn``.

    A response's context is the one it continued from plus its own turn, so a
    chain of N turns holds each message once, in the one segment that added
    it, rather than N growing copies. A segment points only at older
    segments, never at a response or a conversation: deleting the response
    that made a segment frees that response's payload while the responses
    after it still read the segment, and changing a conversation replaces
    the conversation's segment without touching any a response kept. The
    message objects themselves are shared, never copied; nothing may change
    one.

    ``size`` is the size of every message's flattened text, so a prompt
    built on this context is counted without flattening it again.
    """

    __slots__ = ("parent", "size", "turn")

    parent: Context | None
    turn: tuple[dict[str, Any], ...]
    size: PromptSize

    def __init__(self, parent: Context | None, turn: tuple[dict[str, Any], ...]) -> None:
        object.__setattr__(self, "parent", parent)
        object.__setattr__(self, "turn", turn)
        object.__setattr__(self, "size", (PromptSize() if parent is None else parent.size).then(PromptSize.of(turn)))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"Context is immutable; '{name}' cannot be set")

    def __repr__(self) -> str:
        return f"<Context ending with {len(self.turn)} message(s)>"

    def extend(self, messages: Iterable[dict[str, Any]]) -> Context:
        """This context followed by ``messages``; itself when there are none."""
        turn = tuple(messages)
        return Context(self, turn) if turn else self

    def messages(self) -> list[dict[str, Any]]:
        """Every message, oldest first, in a new list. Walked in a loop, so any length of chain is read."""
        turns = []
        context: Context | None = self
        while context is not None:
            turns.append(context.turn)
            context = context.parent
        turns.reverse()
        return list(chain.from_iterable(turns))


# The context before any message.
EMPTY = Context(None, ())


@dataclass(frozen=True)
class StoredResponse:
    payload: dict[str, Any]
    input_items: list[dict[str, Any]]
    # Every chat message that led to this response, and its answer: what a
    # response chained to this one starts from. Instructions are not in it.
    context: Context


class ResponseStore:
    """Thread-safe process-local response records."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._responses: dict[str, StoredResponse] = {}

    def put(
        self,
        payload: dict[str, Any],
        input_items: list[dict[str, Any]],
        context: Context = EMPTY,
    ) -> None:
        """Store a response. ``context`` is kept as given: it cannot change."""
        with self._lock:
            self._responses[str(payload["id"])] = StoredResponse(
                payload=dict(payload),
                input_items=[dict(item) for item in input_items],
                context=context,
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

    def has(self, response_id: str) -> bool:
        with self._lock:
            return response_id in self._responses

    def input_items(
        self, response_id: str, *, limit: int, order: str, after: str | None = None, before: str | None = None
    ) -> Page | None:
        """A page of the response's input items, or None when there is no such response."""
        with self._lock:
            record = self._responses.get(response_id)
            if record is None:
                return None
            return page_of(record.input_items, limit=limit, order=order, after=after, before=before)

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
    entries: Entries
    # The messages of ``entries`` as a context, replaced (never changed) on every append or delete.
    context: Context


def _said(entries: Entries) -> list[dict[str, Any]]:
    return [message for _, message in entries if message is not None]


def _listed(entry: tuple[dict[str, Any], dict[str, Any] | None]) -> dict[str, Any]:
    return entry[0]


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
            self._conversations[resource["id"]] = _Conversation(
                resource=resource, entries=list(entries), context=EMPTY.extend(_said(entries))
            )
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

    def page(self, conversation_id: str, *, limit: int, order: str, after: str | None = None) -> Page | None:
        """A page of the conversation's items, or None when there is no such conversation."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            return None if found is None else page_of(found.entries, _listed, limit=limit, order=order, after=after)

    def item(self, conversation_id: str, item_id: str) -> dict[str, Any] | None:
        """A copy of the oldest item with this ID, or None when it or the conversation is missing."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            entries = () if found is None else found.entries
            return next((dict(item) for item, _ in entries if item["id"] == item_id), None)

    def context(self, conversation_id: str) -> Context | None:
        """The chat messages the items stand for as they are now, or None when there is no such conversation."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            return None if found is None else found.context

    def append(self, conversation_id: str, entries: Entries) -> bool:
        with self._lock:
            found = self._conversations.get(conversation_id)
            if found is None:
                return False
            found.entries.extend(entries)
            found.context = found.context.extend(_said(entries))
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
            # A fork: the responses that read the old context keep it.
            found.context = EMPTY.extend(_said(kept))
            return _copy(found.resource)
