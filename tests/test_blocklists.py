"""The Blocklists module, through its own interface (no HTTP).

Both wire surfaces reach blocklists through this module, so the rules are
pinned here once; the surface tests keep the wire shapes and wording.
"""

from __future__ import annotations

import json

import pytest

from app import blocklists as reasons
from app.blocklists import AZURE_LIMITS, BlocklistError, Blocklists, ItemDraft
from app.config import load_config
from tests.conftest import base_config


@pytest.fixture
def store(tmp_path) -> Blocklists:
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(base_config()), encoding="utf-8")
    return Blocklists(load_config(path))


def refusal(action, *args, **kwargs) -> BlocklistError:
    with pytest.raises(BlocklistError) as caught:
        action(*args, **kwargs)
    return caught.value


def test_put_creates_then_replaces_the_description_and_keeps_items(store):
    blocklist, created = store.put("birds", "first")
    assert created and blocklist.description == "first"
    store.put_items("birds", [ItemDraft(text="falcon", item_id="f")])
    blocklist, created = store.put("birds", "second")
    assert not created and blocklist.description == "second"
    assert [item.item_id for item in blocklist.items] == ["f"]
    assert "birds" in store.names() and store.find("birds") is blocklist


def test_writes_reach_the_loaded_config(store, tmp_path):
    config = store._config
    store.put("birds", "")
    assert "birds" in config.blocklists


def test_delete_is_refused_while_a_content_filter_names_the_blocklist(store):
    in_use = refusal(store.delete, "demo-blocklist")
    assert (in_use.reason, in_use.detail) == (reasons.IN_USE, ["default"])
    store.put("birds", "")
    store.delete("birds")
    assert store.find("birds") is None
    assert refusal(store.delete, "birds").reason == reasons.NOT_FOUND


def test_put_items_upserts_by_id_and_allocates_missing_ids(store):
    store.put("birds", "")
    [(first, created), (anonymous, _)] = store.put_items(
        "birds", [ItemDraft(text="falcon", item_id="f"), ItemDraft(text="kestrel")]
    )
    assert created and first.item_id == "f" and len(anonymous.item_id) == 32
    [(replaced, created)] = store.put_items("birds", [ItemDraft(text="merlin", item_id="f")])
    assert not created
    assert store.get_item("birds", "f").text == "merlin"
    assert [item.text for item in store.get("birds").items] == ["merlin", "kestrel"]


@pytest.mark.parametrize(
    ("drafts", "reason"),
    [
        ([ItemDraft(text="a", item_id="x"), ItemDraft(text="b", item_id="x")], reasons.DUPLICATE_ITEM_ID),
        ([ItemDraft(text="(", is_regex=True)], reasons.INVALID_REGEX),
    ],
)
def test_put_items_refusals_that_apply_with_or_without_limits(store, drafts, reason):
    store.put("birds", "")
    for limits in (None, AZURE_LIMITS):
        assert refusal(store.put_items, "birds", drafts, limits=limits).reason == reason
    assert store.get("birds").items == []


@pytest.mark.parametrize(
    ("drafts", "reason"),
    [
        ([ItemDraft(text="t" * 129)], reasons.TEXT_TOO_LONG),
        ([ItemDraft(text="t", item_id="i" * 65)], reasons.ITEM_ID_TOO_LONG),
        ([ItemDraft(text="t", description="d" * 1025)], reasons.DESCRIPTION_TOO_LONG),
        ([ItemDraft(text="t")] * 101, reasons.TOO_MANY_ITEMS),
    ],
)
def test_item_limits_apply_only_when_asked_for(store, drafts, reason):
    store.put("birds", "")
    assert refusal(store.put_items, "birds", drafts, limits=AZURE_LIMITS).reason == reason
    assert store.get("birds").items == []
    assert len(store.put_items("birds", drafts)) == len(drafts)


def test_a_refused_batch_stores_nothing(store):
    store.put("birds", "")
    batch = [ItemDraft(text="fine", item_id="ok"), ItemDraft(text="(", is_regex=True)]
    refusal(store.put_items, "birds", batch)
    assert store.get("birds").items == []


def test_name_and_description_limits_apply_only_when_asked_for(store):
    assert refusal(store.put, "has space", "", limits=AZURE_LIMITS).reason == reasons.NAME_INVALID
    assert refusal(store.put, "n" * 65, "", limits=AZURE_LIMITS).reason == reasons.NAME_INVALID
    assert refusal(store.put, "ok", "d" * 1025, limits=AZURE_LIMITS).reason == reasons.DESCRIPTION_TOO_LONG
    assert store.find("ok") is None
    _, created = store.put("has space", "d" * 1025)
    assert created


def test_removing_items(store):
    store.put("birds", "")
    store.put_items("birds", [ItemDraft(text="a", item_id="a"), ItemDraft(text="b", item_id="b")])
    store.remove_items("birds", ["a", "never-existed"])
    assert [item.item_id for item in store.get("birds").items] == ["b"]
    assert refusal(store.delete_item, "birds", "a").reason == reasons.ITEM_NOT_FOUND
    store.delete_item("birds", "b")
    assert store.get("birds").items == []
    assert refusal(store.remove_items, "missing", []).reason == reasons.NOT_FOUND
    assert refusal(store.get_item, "missing", "a").reason == reasons.NOT_FOUND
