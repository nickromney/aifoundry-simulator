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
        # A repeat count too large for the compiler, which is an OverflowError and not an re.error.
        ([ItemDraft(text="a{99999999999}", is_regex=True)], reasons.INVALID_REGEX),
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


def test_a_refusal_names_the_blocklist_and_what_was_wrong(store):
    """The surfaces put both in the message a caller reads."""
    store.put("birds", "")
    for reason, detail, draft in (
        (reasons.TEXT_TOO_LONG, 128, ItemDraft(text="t" * 129)),
        (reasons.ITEM_ID_TOO_LONG, 64, ItemDraft(text="t", item_id="i" * 65)),
        (reasons.DESCRIPTION_TOO_LONG, 1024, ItemDraft(text="t", description="d" * 1025)),
        (reasons.INVALID_REGEX, "missing ), unterminated subpattern at position 0", ItemDraft(text="(", is_regex=True)),
    ):
        refused = refusal(store.put_items, "birds", [draft], limits=AZURE_LIMITS)
        assert (refused.reason, refused.name, refused.detail) == (reason, "birds", detail)
        assert str(refused) == f"{reason}: birds"

    twice = refusal(store.put_items, "birds", [ItemDraft(text="t", item_id="x")] * 2)
    assert (twice.name, twice.detail) == ("birds", "x")
    too_many = refusal(store.put_items, "birds", [ItemDraft(text="t")] * 101, limits=AZURE_LIMITS)
    assert (too_many.name, too_many.detail) == ("birds", 100)
    bad_name = refusal(store.put, "has space", "", limits=AZURE_LIMITS)
    assert (bad_name.name, bad_name.detail) == ("has space", 64)
    described = refusal(store.put, "birds", "d" * 1025, limits=AZURE_LIMITS)
    assert (described.name, described.detail) == ("birds", 1024)

    assert refusal(store.delete, "demo-blocklist").name == "demo-blocklist"
    assert refusal(store.get, "missing").name == "missing"
    assert refusal(store.get_item, "birds", "gone").name == "birds/gone"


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


# Item writes tell the app (review C2): the app flushes the semantic cache.


def test_on_change_runs_after_each_item_write_that_took_effect(tmp_path):
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(base_config()), encoding="utf-8")
    calls: list[str] = []
    store = Blocklists(load_config(path), on_change=lambda: calls.append("changed"))

    store.put("birds", "")
    store.put("birds", "description only")
    assert calls == []
    store.put_items("birds", [ItemDraft(text="a", item_id="a"), ItemDraft(text="b", item_id="b")])
    assert calls == ["changed"]
    store.remove_items("birds", ["never-existed"])
    assert calls == ["changed"]
    store.remove_items("birds", ["a"])
    store.delete_item("birds", "b")
    assert calls == ["changed"] * 3

    refusal(store.put_items, "birds", [ItemDraft(text="fine"), ItemDraft(text="(", is_regex=True)])
    refusal(store.put_items, "missing", [ItemDraft(text="fine")])
    refusal(store.delete_item, "birds", "a")
    refusal(store.remove_items, "missing", ["a"])
    assert calls == ["changed"] * 3


# Compiled search patterns (review P2). Every regex item keeps the
# case-insensitive pattern it is searched with, built once when it is loaded
# or written, so matching never compiles.


def _compile_counter(monkeypatch) -> list[str]:
    import re

    compiled: list[str] = []
    real = vars(re)["_compile"]  # CPython's private compile-or-cache step behind re.search

    def counting(pattern, flags):
        compiled.append(pattern if isinstance(pattern, str) else pattern.pattern)
        return real(pattern, flags)

    monkeypatch.setattr(re, "_compile", counting)
    return compiled


def test_loaded_and_written_regex_items_carry_their_search_pattern(store):
    import re

    [literal, loaded] = store.get("demo-blocklist").items
    assert literal.pattern is None
    assert loaded.pattern is not None and loaded.pattern.pattern == loaded.text
    assert loaded.pattern.flags & re.IGNORECASE

    store.put("birds", "")
    [(written, _)] = store.put_items("birds", [ItemDraft(text="Fal[ck]on", is_regex=True, item_id="f")])
    assert written.pattern.pattern == "Fal[ck]on" and written.pattern.flags & re.IGNORECASE
    # Replacement rebuilds it, and a literal replacement drops it.
    [(replaced, _)] = store.put_items("birds", [ItemDraft(text="kes.rel", is_regex=True, item_id="f")])
    assert store.get_item("birds", "f").pattern is replaced.pattern
    assert replaced.pattern.pattern == "kes.rel"
    [(literal_now, _)] = store.put_items("birds", [ItemDraft(text="kes.rel", item_id="f")])
    assert literal_now.pattern is None


def test_the_pattern_is_not_part_of_item_identity_or_repr(store):
    import dataclasses

    from app.config import BlocklistItem

    one = BlocklistItem(item_id="x", text="a+", is_regex=True)
    assert one == BlocklistItem(item_id="x", text="a+", is_regex=True)
    assert "pattern" not in repr(one)
    rebuilt = dataclasses.replace(one, text="b+").pattern
    assert rebuilt is not None and rebuilt.pattern == "b+"
    assert dataclasses.replace(one, is_regex=False).pattern is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        one.text = "c+"  # ty: ignore[invalid-assignment]


def test_matching_beyond_the_re_cache_compiles_nothing(store, monkeypatch):
    """At 520 regex items CPython's 512-slot cache thrashed: every scan recompiled every item."""
    from app.content_safety import match_blocklists

    store.put("many", "")
    store.put_items("many", [ItemDraft(text=f"term{i:04}", is_regex=True, item_id=str(i)) for i in range(1000)])
    blocklist = store.get("many")
    compiled = _compile_counter(monkeypatch)
    for _ in range(3):
        assert match_blocklists("abc", [blocklist]) == []
    hits = match_blocklists("xx TERM0519 and term0999", [blocklist])
    assert compiled == []
    assert [match.item_id for match in hits] == ["519", "999"]


def test_a_refused_batch_keeps_the_installed_patterns(store):
    store.put("birds", "")
    store.put_items("birds", [ItemDraft(text="fal.on", is_regex=True, item_id="f")])
    before = store.get_item("birds", "f").pattern
    batch = [ItemDraft(text="kes.rel", is_regex=True, item_id="f"), ItemDraft(text="(", is_regex=True)]
    assert refusal(store.put_items, "birds", batch).reason == reasons.INVALID_REGEX
    assert store.get_item("birds", "f").pattern is before
