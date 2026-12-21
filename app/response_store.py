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

from app.engine import PromptSize, prompt_characters


@dataclass(frozen=True)
class Page:
    """One page of a list: copies of the items returned, and whether more lie beyond them."""

    data: list[dict[str, Any]]
    has_more: bool


def _itself(item: Any) -> Any:
    return item


def page_of[T](
    entries: Sequence[T],
    item_of: Callable[[T], dict[str, Any]] = _itself,
    *,
    limit: int,
    order: str,
    after: str | None = None,
) -> Page | None:
    """Up to ``limit`` of ``entries`` in ``order`` ("asc" is as stored), copying only the items returned.

    ``after`` names the item the page follows; with repeated IDs it is the
    first one met in the requested order. None when no item has that ID.
    """
    count = len(entries)

    def at(position: int) -> dict[str, Any]:
        return item_of(entries[position if order == "asc" else count - 1 - position])

    start = 0
    if after is not None:
        found = next((position for position in range(count) if at(position)["id"] == after), None)
        if found is None:
            return None
        start = found + 1
    stop = min(count, start + limit)
    return Page([dict(at(position)) for position in range(start, stop)], has_more=stop < count)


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
    ``characters()`` is kept once first counted: the one slot set after a
    context is made, and only to the value its messages already fix.
    """

    __slots__ = ("_characters", "parent", "size", "turn")

    parent: Context | None
    turn: tuple[dict[str, Any], ...]
    size: PromptSize
    # Unset until ``characters()`` is first called here or after here.
    _characters: int

    def __init__(self, parent: Context | None, turn: tuple[dict[str, Any], ...]) -> None:
        object.__setattr__(self, "parent", parent)
        object.__setattr__(self, "turn", turn)
        object.__setattr__(self, "size", (PromptSize() if parent is None else parent.size).then(PromptSize.of(turn)))

    def characters(self) -> int:
        """``prompt_characters(self.messages())``: what a rate limit charges for the turns a request continues from.

        A list counts the sum of its items, so this is the parent's count
        plus the turn's. Each segment counts its turn the first time it or a
        later one is read and keeps the total, which its messages fix: a
        request continuing a chain counts only the turns since the last one
        read, and a deployment with no token limit never counts at all.
        """
        uncounted: list[Context] = []
        total = 0
        context: Context | None = self
        while context is not None:
            counted = getattr(context, "_characters", None)
            if counted is not None:
                total = counted
                break
            uncounted.append(context)
            context = context.parent
        for segment in reversed(uncounted):
            total += prompt_characters(list(segment.turn))
            object.__setattr__(segment, "_characters", total)
        return total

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


def _output_ids(payload: dict[str, Any]) -> set[str]:
    return {item["id"] for item in payload.get("output", ())}


class ResponseStore:
    """Thread-safe process-local response records."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._responses: dict[str, StoredResponse] = {}
        # The id of every output item of a stored response, so looking one up does not walk them all.
        self._outputs: set[str] = set()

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
            self._outputs |= _output_ids(payload)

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

    def has_output(self, item_id: str) -> bool:
        """Whether a stored response's output has an item with this id."""
        with self._lock:
            return item_id in self._outputs

    def input_items(self, response_id: str, *, limit: int, order: str, after: str | None = None) -> Page | None:
        """A page of the response's input items, or None when there is no such response or ``after`` item."""
        with self._lock:
            record = self._responses.get(response_id)
            return None if record is None else page_of(record.input_items, limit=limit, order=order, after=after)

    def delete(self, response_id: str) -> bool:
        with self._lock:
            record = self._responses.pop(response_id, None)
            if record is None:
                return False
            self._outputs -= _output_ids(record.payload)
            return True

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
    # The ID of every item in ``entries``: no two share one, so a cursor or a delete names one item.
    ids: set[str]


def _distinct(entries: Entries, taken: set[str]) -> Entries:
    """``entries``, each with an ID not in ``taken`` and not met earlier here; their IDs join ``taken``.

    A caller names its own function calls and sends reasoning items back, so
    an ID can arrive twice. The second gets a new one: a list read by
    ``after`` could not get past two items of one ID.
    """
    distinct: Entries = []
    for item, message in entries:
        if item["id"] in taken:
            item = {**item, "id": f"item_{uuid.uuid4().hex[:24]}"}
        taken.add(item["id"])
        distinct.append((item, message))
    return distinct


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
        ids: set[str] = set()
        entries = _distinct(entries, ids)
        with self._lock:
            self._conversations[resource["id"]] = _Conversation(
                resource=resource, entries=entries, context=EMPTY.extend(_said(entries)), ids=ids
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
        """A page of the conversation's items, or None when there is no such conversation or ``after`` item."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            return None if found is None else page_of(found.entries, _listed, limit=limit, order=order, after=after)

    def item(self, conversation_id: str, item_id: str) -> dict[str, Any] | None:
        """A copy of the item with this ID, or None when it or the conversation is missing."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            entries = () if found is None else found.entries
            return next((dict(item) for item, _ in entries if item["id"] == item_id), None)

    def context(self, conversation_id: str) -> Context | None:
        """The chat messages the items stand for as they are now, or None when there is no such conversation."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            return None if found is None else found.context

    def append(self, conversation_id: str, entries: Entries) -> Entries | None:
        """The entries as the conversation now holds them, or None when there is no such conversation."""
        with self._lock:
            found = self._conversations.get(conversation_id)
            if found is None:
                return None
            entries = _distinct(entries, found.ids)
            found.entries.extend(entries)
            found.context = found.context.extend(_said(entries))
            return entries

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
            found.ids.discard(item_id)
            # A fork: the responses that read the old context keep it.
            found.context = EMPTY.extend(_said(kept))
            return _copy(found.resource)
