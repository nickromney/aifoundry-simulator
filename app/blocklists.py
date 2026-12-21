"""The loaded text blocklists and every rule for changing them.

Two wire surfaces write blocklists: the Content Safety data plane
(``app/routes/content_safety_api.py``, Azure's wire shape) and the management
API (``app/management_resources.py``, config-file shape). Both go through
``Blocklists``, so upsert-by-id, id allocation, the regular expression check,
the delete conflict rule and the size limits live here once. The surfaces
keep only what differs between them: parsing their own body shape, and
turning a ``BlocklistError`` into their own error envelope and wording.

``Blocklists`` wraps the same dict the loaded config holds, so content filter
policies see every change immediately and ``validate_references`` keeps
working on the config.

``Blocklists`` is also the one place both surfaces change items, so it calls
``on_change`` after every item write that took effect. The app passes the
semantic cache's flush: a cached answer was filtered under the old items, and
a request in flight while the items change must not store its answer either
(see ``SemanticCache.begin``). A refused write raises before anything changes
and calls nothing, so valid cache hits survive it.

Limits are opt-in per call. Microsoft documents them for the data plane, which
passes ``AZURE_LIMITS``; the config file and the management API pass none
(see docs/CONTENT-SAFETY.md).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.config import Blocklist, BlocklistItem, FoundryConfig, referrers

# Why a change was refused. ``BlocklistError.detail`` carries the limit that
# was exceeded, the referring content filters, or the regex error text.
NOT_FOUND = "not_found"
ITEM_NOT_FOUND = "item_not_found"
IN_USE = "in_use"
NAME_INVALID = "name_invalid"
DESCRIPTION_TOO_LONG = "description_too_long"
TOO_MANY_ITEMS = "too_many_items"
TEXT_TOO_LONG = "text_too_long"
ITEM_ID_TOO_LONG = "item_id_too_long"
DUPLICATE_ITEM_ID = "duplicate_item_id"
INVALID_REGEX = "invalid_regex"


class BlocklistError(Exception):
    """A refused blocklist change; each wire surface words it for itself."""

    def __init__(self, reason: str, *, name: str, detail: Any = None) -> None:
        super().__init__(f"{reason}: {name}")
        self.reason = reason
        self.name = name
        self.detail = detail


@dataclass(frozen=True)
class BlocklistLimits:
    """Size limits from the 2024-09-01 Text Blocklists reference."""

    name_length: int = 64
    name_pattern: re.Pattern[str] = re.compile(r"[0-9A-Za-z._~-]+")
    description_length: int = 1024
    item_text_length: int = 128
    item_id_length: int = 64
    items_per_request: int = 100


AZURE_LIMITS = BlocklistLimits()


@dataclass(frozen=True)
class ItemDraft:
    """One item to add or replace. Without ``item_id`` a new id is allocated."""

    text: str
    is_regex: bool = False
    description: str = ""
    item_id: str | None = None


class Blocklists:
    def __init__(self, config: FoundryConfig, *, on_change: Callable[[], object] | None = None) -> None:
        self._config = config
        self._lists = config.blocklists
        self._on_change = on_change

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    # Reads.

    def names(self) -> list[str]:
        return sorted(self._lists)

    def all(self) -> list[Blocklist]:
        return list(self._lists.values())

    def find(self, name: str) -> Blocklist | None:
        return self._lists.get(name)

    def get(self, name: str) -> Blocklist:
        blocklist = self._lists.get(name)
        if blocklist is None:
            raise BlocklistError(NOT_FOUND, name=name)
        return blocklist

    def get_item(self, name: str, item_id: str) -> BlocklistItem:
        blocklist = self.get(name)
        index = _index_of(blocklist, item_id)
        if index is None:
            raise BlocklistError(ITEM_NOT_FOUND, name=f"{name}/{item_id}")
        return blocklist.items[index]

    # Blocklists.

    def put(self, name: str, description: str, *, limits: BlocklistLimits | None = None) -> tuple[Blocklist, bool]:
        """Create a blocklist or replace its description; items are kept. Returns (blocklist, created)."""
        if limits is not None:
            if len(name) > limits.name_length or not limits.name_pattern.fullmatch(name):
                raise BlocklistError(NAME_INVALID, name=name, detail=limits.name_length)
            if len(description) > limits.description_length:
                raise BlocklistError(DESCRIPTION_TOO_LONG, name=name, detail=limits.description_length)
        existing = self._lists.get(name)
        if existing is None:
            self._lists[name] = Blocklist(name=name, description=description)
            return self._lists[name], True
        existing.description = description
        return existing, False

    def delete(self, name: str) -> None:
        """Delete a blocklist and its items, unless a content filter still names it."""
        self.get(name)
        users = referrers(self._config, "blocklist", name)
        if users:
            raise BlocklistError(IN_USE, name=name, detail=users)
        del self._lists[name]

    # Items.

    def put_items(
        self, name: str, drafts: list[ItemDraft], *, limits: BlocklistLimits | None = None
    ) -> list[tuple[BlocklistItem, bool]]:
        """Add or replace items by id, all or none. Returns (item, created) per draft, in order."""
        blocklist = self.get(name)
        if limits is not None and len(drafts) > limits.items_per_request:
            raise BlocklistError(TOO_MANY_ITEMS, name=name, detail=limits.items_per_request)
        seen_ids: set[str] = set()
        items = [_item_from(name, draft, limits, seen_ids) for draft in drafts]
        stored: list[tuple[BlocklistItem, bool]] = []
        for item in items:
            index = _index_of(blocklist, item.item_id)
            if index is None:
                blocklist.items.append(item)
            else:
                blocklist.items[index] = item
            stored.append((item, index is None))
        self._changed()
        return stored

    def remove_items(self, name: str, item_ids: list[str]) -> None:
        """Remove the listed items; ids the blocklist does not hold are ignored."""
        blocklist = self.get(name)
        doomed = set(item_ids)
        kept = [item for item in blocklist.items if item.item_id not in doomed]
        if len(kept) == len(blocklist.items):
            return
        blocklist.items = kept
        self._changed()

    def delete_item(self, name: str, item_id: str) -> None:
        """Remove one item, which must exist."""
        self.get_item(name, item_id)
        self.remove_items(name, [item_id])


def _check_draft(name: str, draft: ItemDraft, limits: BlocklistLimits | None, seen_ids: set[str]) -> None:
    if limits is not None and len(draft.text) > limits.item_text_length:
        raise BlocklistError(TEXT_TOO_LONG, name=name, detail=limits.item_text_length)
    if draft.item_id is not None:
        if limits is not None and len(draft.item_id) > limits.item_id_length:
            raise BlocklistError(ITEM_ID_TOO_LONG, name=name, detail=limits.item_id_length)
        if draft.item_id in seen_ids:
            raise BlocklistError(DUPLICATE_ITEM_ID, name=name, detail=draft.item_id)
        seen_ids.add(draft.item_id)
    if limits is not None and len(draft.description) > limits.description_length:
        raise BlocklistError(DESCRIPTION_TOO_LONG, name=name, detail=limits.description_length)


def _item_from(name: str, draft: ItemDraft, limits: BlocklistLimits | None, seen_ids: set[str]) -> BlocklistItem:
    _check_draft(name, draft, limits, seen_ids)
    try:
        # Compiles a regex item's search pattern, once, before anything is stored.
        return BlocklistItem(
            item_id=draft.item_id or uuid.uuid4().hex,
            text=draft.text,
            is_regex=draft.is_regex,
            description=draft.description,
        )
    except re.error as exc:
        raise BlocklistError(INVALID_REGEX, name=name, detail=str(exc)) from exc


def _index_of(blocklist: Blocklist, item_id: str) -> int | None:
    return next((index for index, item in enumerate(blocklist.items) if item.item_id == item_id), None)
