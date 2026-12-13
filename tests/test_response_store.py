"""The response and conversation stores, without HTTP.

`make mutation-gate` holds app.response_store to zero surviving mutants
against this file and tests/test_tools_and_state.py.
"""

from __future__ import annotations

import random
import sys
import threading
import weakref

import pytest

from app.engine import PromptSize, prompt_text_from_messages
from app.response_store import EMPTY, Context, ConversationStore, Page, ResponseStore, page_of


def must[T](value: T | None) -> T:
    assert value is not None
    return value


def message(text):
    return {"role": "user", "content": text}


def entry(item_id, text):
    return ({"id": item_id, "type": "message"}, message(text))


def test_a_stored_response_is_read_back_as_copies_and_deleted_once():
    store = ResponseStore()
    payload, items = {"id": "resp_1", "status": "completed"}, [{"id": "msg_1"}]
    store.put(payload, items)
    payload["status"] = "changed after the put"
    items[0]["id"] = "changed after the put"

    found = must(store.get("resp_1"))
    assert (found.payload, found.input_items, found.context) == (
        {"id": "resp_1", "status": "completed"},
        [{"id": "msg_1"}],
        EMPTY,
    )
    assert found.context.messages() == []
    found.payload["status"] = "changed by a reader"
    found.input_items[0]["id"] = "changed by a reader"
    assert must(store.get("resp_1")).payload["status"] == "completed"
    assert must(store.get("resp_1")).input_items == [{"id": "msg_1"}]

    assert store.count() == 1
    assert store.get("resp_missing") is None
    assert store.delete("resp_missing") is False
    assert store.delete("resp_1") is True
    assert store.delete("resp_1") is False
    assert store.count() == 0


def retained(*contexts):
    """(segments, message references) reachable from ``contexts``, each segment counted once."""
    seen: set[int] = set()
    references = 0
    for context in contexts:
        while context is not None and id(context) not in seen:
            seen.add(id(context))
            references += len(context.turn)
            context = context.parent
    return len(seen), references


def test_a_context_is_its_parent_then_its_turn_and_cannot_change():
    first = EMPTY.extend([message("one"), message("two")])
    second = first.extend(iter([message("three")]))
    assert type(second) is Context and (first.parent, second.parent) == (EMPTY, first)
    assert type(second.turn) is tuple and [m["content"] for m in second.turn] == ["three"]
    assert [m["content"] for m in second.messages()] == ["one", "two", "three"]
    assert second.messages()[0] is first.messages()[0] is first.turn[0]
    # Nothing to add is the same context, not a new empty segment.
    assert second.extend([]) is second and EMPTY.extend(()) is EMPTY
    assert EMPTY.parent is None and EMPTY.turn == () and EMPTY.messages() == []
    root = Context(None, (message("alone"),))
    assert root.messages() == [message("alone")] and root.size == PromptSize.of([message("alone")])
    with pytest.raises(AttributeError, match="Context is immutable; 'turn' cannot be set"):
        second.turn = ()
    with pytest.raises(AttributeError):
        second.other = 1  # type: ignore[attr-defined]
    assert repr(second) == "<Context ending with 1 message(s)>"
    # Each read is a new list: a caller changing it changes no context.
    read = second.messages()
    read.append(message("a caller's own"))
    assert second.messages() is not read and len(second.messages()) == 3


def test_a_chain_shares_each_message_once_and_reads_back_whole():
    """Each response's context is the previous one's plus its own turn: one segment per turn, nothing copied."""
    store = ResponseStore()
    turns = 50
    for turn in range(turns):
        before = must(store.get(f"resp_{turn - 1}")).context if turn else EMPTY
        store.put({"id": f"resp_{turn}"}, [], before.extend([message(f"ask {turn}"), message(f"answer {turn}")]))
    contexts = [must(store.get(f"resp_{turn}")).context for turn in range(turns)]
    assert [m["content"] for m in contexts[-1].messages()] == [
        text for turn in range(turns) for text in (f"ask {turn}", f"answer {turn}")
    ]
    assert contexts[-1].messages()[0] is contexts[0].messages()[0]
    assert must(store.get(f"resp_{turns - 1}")).context is contexts[-1]  # a read hands out the stored context
    # Linear, not quadratic: one segment and two references per turn, plus the empty start.
    assert retained(*contexts) == (turns + 1, 2 * turns)
    # A branch from an early response shares that response's prefix and nothing after it.
    branch = contexts[2].extend([message("elsewhere")])
    assert [m["content"] for m in branch.messages()][-2:] == ["answer 2", "elsewhere"]
    assert len(contexts[-1].messages()) == 2 * turns
    assert retained(*contexts, branch) == (turns + 2, 2 * turns + 1)


def test_a_chain_longer_than_the_recursion_limit_reads_writes_and_frees():
    length = 3 * sys.getrecursionlimit()
    store = ResponseStore()
    context = EMPTY
    for turn in range(length):
        context = context.extend([message(str(turn))])
    store.put({"id": "resp_long"}, [], context)
    read = must(store.get("resp_long")).context.messages()
    assert len(read) == length and (read[0]["content"], read[-1]["content"]) == ("0", str(length - 1))
    repr(context)
    del context, read
    assert store.delete("resp_long") is True  # freeing a deep chain does not recurse either


def test_deleting_a_response_frees_its_payload_but_not_the_context_a_later_one_reads():
    class Marker:
        pass

    marker = Marker()
    freed = weakref.ref(marker)
    store = ResponseStore()
    first = EMPTY.extend([message("My name is Ada."), message("Hello Ada.")])
    store.put({"id": "resp_1", "marker": marker}, [{"id": "msg_1", "marker": marker}], first)
    store.put({"id": "resp_2"}, [], must(store.get("resp_1")).context.extend([message("Name?"), message("Ada.")]))
    del marker
    assert store.delete("resp_1") is True
    assert freed() is None
    continued = must(store.get("resp_2")).context
    assert [m["content"] for m in continued.messages()] == ["My name is Ada.", "Hello Ada.", "Name?", "Ada."]


def test_conversation_lifecycle():
    store = ConversationStore()
    created = store.create({"topic": "demo"}, [entry("msg_1", "one")])
    conversation_id = created["id"]
    assert conversation_id.startswith("conv_") and len(conversation_id) == len("conv_") + 24
    assert set(conversation_id[5:]) <= set("0123456789abcdef")
    assert created == {
        "id": conversation_id,
        "object": "conversation",
        "created_at": created["created_at"],
        "metadata": {"topic": "demo"},
    }
    assert isinstance(created["created_at"], int)
    assert store.create({}, [])["id"] != conversation_id

    created["metadata"]["topic"] = "changed by a reader"
    assert must(store.get(conversation_id))["metadata"] == {"topic": "demo"}
    assert must(store.set_metadata(conversation_id, {"topic": "new"}))["metadata"] == {"topic": "new"}
    assert must(store.get(conversation_id))["metadata"] == {"topic": "new"}

    assert store.append(conversation_id, [entry("msg_2", "two"), entry("msg_3", "three")]) is True
    assert ids(must(store.page(conversation_id, limit=100, order="asc"))) == ["msg_1", "msg_2", "msg_3"]
    assert [m["content"] for m in must(store.context(conversation_id)).messages()] == ["one", "two", "three"]
    must(store.page(conversation_id, limit=100, order="asc")).data[0]["id"] = "changed by a reader"
    assert ids(must(store.page(conversation_id, limit=1, order="asc"))) == ["msg_1"]

    assert store.delete_item(conversation_id, "msg_missing") is None
    assert must(store.delete_item(conversation_id, "msg_2"))["id"] == conversation_id
    assert ids(must(store.page(conversation_id, limit=100, order="asc"))) == ["msg_1", "msg_3"]
    assert [m["content"] for m in must(store.context(conversation_id)).messages()] == ["one", "three"]

    assert store.delete(conversation_id) is True
    assert store.delete(conversation_id) is False


def test_a_missing_conversation_answers_none_or_false_everywhere():
    store = ConversationStore()
    assert store.get("conv_missing") is None
    assert store.set_metadata("conv_missing", {}) is None
    assert store.page("conv_missing", limit=1, order="asc") is None
    assert store.item("conv_missing", "msg_1") is None
    assert store.context("conv_missing") is None
    assert store.append("conv_missing", [entry("msg_1", "one")]) is False
    assert store.delete_item("conv_missing", "msg_1") is None
    assert store.delete("conv_missing") is False


def reasoning(item_id):
    return ({"id": item_id, "type": "reasoning"}, None)


def test_a_conversation_context_is_a_snapshot_that_later_changes_fork_from():
    store = ConversationStore()
    assert store.context(store.create({}, [])["id"]) is EMPTY
    conversation_id = store.create({}, [entry("msg_1", "one"), reasoning("rs_1")])["id"]
    read = must(store.context(conversation_id))
    assert [m["content"] for m in read.messages()] == ["one"]  # reasoning stands for no message
    assert must(store.context(conversation_id)) is read

    assert store.append(conversation_id, [reasoning("rs_2")]) is True
    assert must(store.context(conversation_id)) is read  # nothing said, nothing added
    store.append(conversation_id, [entry("msg_2", "two"), reasoning("rs_3"), entry("msg_3", "three")])
    grown = must(store.context(conversation_id))
    assert grown.parent is read and [m["content"] for m in grown.turn] == ["two", "three"]
    assert [m["content"] for m in read.messages()] == ["one"]  # the earlier read is unchanged

    store.delete_item(conversation_id, "msg_1")
    edited = must(store.context(conversation_id))
    assert [m["content"] for m in edited.messages()] == ["two", "three"]
    assert edited.parent is EMPTY and edited.turn[0] is grown.turn[0]  # a fork sharing the messages
    assert [m["content"] for m in grown.messages()] == ["one", "two", "three"]
    store.delete_item(conversation_id, "rs_1")
    assert [m["content"] for m in must(store.context(conversation_id)).messages()] == ["two", "three"]


def test_a_conversation_retains_each_message_once():
    store = ConversationStore()
    conversation_id = store.create({}, [])["id"]
    for turn in range(100):
        store.append(conversation_id, [entry(f"msg_{turn}a", "ask"), entry(f"msg_{turn}b", "answer")])
    assert retained(must(store.context(conversation_id))) == (101, 200)


def test_concurrent_appends_lose_nothing_and_the_context_matches_the_items():
    store = ConversationStore()
    conversation_id = store.create({}, [])["id"]
    start = threading.Barrier(8)

    def append(worker):
        start.wait()
        for turn in range(200):
            store.append(conversation_id, [entry(f"msg_{worker}_{turn}", f"{worker}:{turn}")])

    threads = [threading.Thread(target=append, args=(worker,)) for worker in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    listed = must(store.page(conversation_id, limit=10_000, order="asc")).data
    said = must(store.context(conversation_id)).messages()
    assert len(listed) == len(said) == 1600
    assert [item["id"].removeprefix("msg_").replace("_", ":") for item in listed] == [m["content"] for m in said]


# --- Pages: conversation items and a response's input items ---------------


def ids(page):
    return [item["id"] for item in page.data]


def items(count):
    return [{"id": f"msg_{n}", "type": "message"} for n in range(count)]


def test_a_page_is_read_in_either_order_with_more_flagged():
    listed = items(5)
    assert (ids(page_of(listed, limit=2, order="asc")), page_of(listed, limit=2, order="asc").has_more) == (
        ["msg_0", "msg_1"],
        True,
    )
    assert ids(page_of(listed, limit=2, order="desc")) == ["msg_4", "msg_3"]
    exact = page_of(listed, limit=5, order="desc")
    assert (ids(exact), exact.has_more, exact.missing) == (["msg_4", "msg_3", "msg_2", "msg_1", "msg_0"], False, None)
    assert page_of([], limit=20, order="asc") == Page([], has_more=False)


def test_after_and_before_count_from_the_cursor_in_the_requested_order():
    listed = items(6)
    assert ids(page_of(listed, limit=2, order="asc", after="msg_1")) == ["msg_2", "msg_3"]
    assert page_of(listed, limit=2, order="asc", after="msg_1").has_more is True
    assert ids(page_of(listed, limit=2, order="desc", after="msg_4")) == ["msg_3", "msg_2"]
    last = page_of(listed, limit=2, order="asc", after="msg_3")
    assert (ids(last), last.has_more) == (["msg_4", "msg_5"], False)
    assert page_of(listed, limit=2, order="asc", after="msg_5") == Page([], has_more=False)
    assert page_of(listed, limit=2, order="desc", after="msg_0") == Page([], has_more=False)
    # ``before`` gives the items nearest the cursor, still in the requested order.
    nearest = page_of(listed, limit=2, order="asc", before="msg_4")
    assert (ids(nearest), nearest.has_more) == (["msg_2", "msg_3"], True)
    first = page_of(listed, limit=2, order="asc", before="msg_2")
    assert (ids(first), first.has_more) == (["msg_0", "msg_1"], False)
    assert ids(page_of(listed, limit=3, order="desc", before="msg_1")) == ["msg_4", "msg_3", "msg_2"]
    assert page_of(listed, limit=2, order="asc", before="msg_0") == Page([], has_more=False)
    # Both: the page between them, taken from the ``after`` side.
    between = page_of(listed, limit=2, order="asc", after="msg_0", before="msg_5")
    assert (ids(between), between.has_more) == (["msg_1", "msg_2"], True)
    assert ids(page_of(listed, limit=9, order="asc", after="msg_0", before="msg_3")) == ["msg_1", "msg_2"]
    assert page_of(listed, limit=2, order="asc", after="msg_4", before="msg_1") == Page([], has_more=False)


def test_a_cursor_that_is_not_there_is_named_and_the_first_match_wins():
    listed = items(3)
    assert page_of(listed, limit=2, order="asc", after="msg_9") == Page([], missing="after")
    assert page_of(listed, limit=2, order="asc", before="msg_9").has_more is False
    assert page_of(listed, limit=2, order="asc", before="msg_9") == Page([], missing="before")
    assert page_of(listed, limit=2, order="asc", after="msg_9", before="msg_0") == Page([], missing="after")
    assert page_of(listed, limit=2, order="asc", after="msg_0", before="msg_9") == Page([], missing="before")
    twice = [
        {"id": "a", "n": 0},
        {"id": "dup", "n": 1},
        {"id": "b", "n": 2},
        {"id": "dup", "n": 3},
        {"id": "c", "n": 4},
    ]
    assert [item["n"] for item in page_of(twice, limit=9, order="asc", after="dup").data] == [2, 3, 4]
    assert [item["n"] for item in page_of(twice, limit=9, order="desc", after="dup").data] == [2, 1, 0]
    assert [item["n"] for item in page_of(twice, limit=9, order="asc", before="dup").data] == [0]
    assert [item["n"] for item in page_of(twice, limit=9, order="desc", before="dup").data] == [4]


def test_a_page_copies_only_the_items_it_returns():
    copied = []

    class Watched(dict):
        def __iter__(self):
            copied.append(self["id"])
            return super().__iter__()

        def keys(self):
            copied.append(self["id"])
            return super().keys()

    listed = [Watched(id=f"msg_{n}") for n in range(1000)]
    found = page_of(listed, limit=3, order="desc")
    assert ids(found) == ["msg_999", "msg_998", "msg_997"] and found.has_more is True
    assert copied == ["msg_999", "msg_998", "msg_997"]
    assert all(
        type(item) is dict and item is not original for item, original in zip(found.data, listed[:996:-1], strict=True)
    )


def test_conversation_pages_and_single_items_are_copies_read_under_the_lock():
    store = ConversationStore()
    conversation_id = store.create({}, [entry(f"msg_{n}", str(n)) for n in range(5)])["id"]
    newest = must(store.page(conversation_id, limit=2, order="desc"))
    assert (ids(newest), newest.has_more) == (["msg_4", "msg_3"], True)
    assert ids(must(store.page(conversation_id, limit=9, order="asc", after="msg_2"))) == ["msg_3", "msg_4"]
    assert must(store.page(conversation_id, limit=2, order="asc", after="msg_9")).missing == "after"
    newest.data[0]["id"] = "changed by a reader"
    assert ids(must(store.page(conversation_id, limit=1, order="desc"))) == ["msg_4"]

    assert must(store.item(conversation_id, "msg_2")) == {"id": "msg_2", "type": "message"}
    must(store.item(conversation_id, "msg_2"))["id"] = "changed by a reader"
    assert must(store.item(conversation_id, "msg_2"))["id"] == "msg_2"
    assert store.item(conversation_id, "msg_9") is None

    # A deleted item is no longer a cursor, and the items either side close up.
    store.delete_item(conversation_id, "msg_2")
    assert must(store.page(conversation_id, limit=2, order="asc", after="msg_2")).missing == "after"
    assert ids(must(store.page(conversation_id, limit=9, order="asc", after="msg_1"))) == ["msg_3", "msg_4"]
    assert store.item(conversation_id, "msg_2") is None
    store.append(conversation_id, [entry("msg_5", "5")])
    assert ids(must(store.page(conversation_id, limit=9, order="desc", after="msg_4"))) == ["msg_3", "msg_1", "msg_0"]

    assert store.page("conv_missing", limit=1, order="asc") is None
    assert store.item("conv_missing", "msg_0") is None


def test_a_responses_input_items_are_paged_from_the_stored_copy():
    store = ResponseStore()
    given = items(21)
    store.put({"id": "resp_1"}, given)
    given[0]["id"] = "changed after the put"
    assert store.has("resp_1") is True and store.has("resp_missing") is False
    first = must(store.input_items("resp_1", limit=20, order="asc"))
    assert (ids(first)[0], len(first.data), first.has_more) == ("msg_0", 20, True)
    rest = must(store.input_items("resp_1", limit=20, order="asc", after=first.data[-1]["id"]))
    assert (ids(rest), rest.has_more) == (["msg_20"], False)
    assert ids(must(store.input_items("resp_1", limit=1, order="desc"))) == ["msg_20"]
    assert ids(must(store.input_items("resp_1", limit=1, order="desc", before="msg_19"))) == ["msg_20"]
    assert must(store.input_items("resp_1", limit=1, order="asc", before="msg_x")).missing == "before"
    first.data[0]["id"] = "changed by a reader"
    assert ids(must(store.input_items("resp_1", limit=1, order="asc"))) == ["msg_0"]
    assert store.input_items("resp_missing", limit=1, order="asc") is None


# --- The prompt size each context carries -----------------------------------

WHITESPACE = [" ", "\t", "\n", "　", " ", "\x1c", " ", "\x85"]
PIECES = ["a", "é", "日本", "مرحبا", "😀", ":", "x y", "", *WHITESPACE]


def oracle(messages):
    """The original count: flatten every message, then strip."""
    return len(prompt_text_from_messages(messages).strip())


def random_text(rng):
    return "".join(rng.choice(PIECES) for _ in range(rng.randint(0, 5)))


def random_message(rng):
    if rng.random() < 0.05:
        return rng.choice([None, "not a message", 5, ["x"]])
    found = {}
    if rng.random() < 0.9:
        found["role"] = rng.choice(["user", "assistant", "system", "tool", "", " ", "　x", 7, None])
    kind = rng.random()
    if kind < 0.5:
        found["content"] = random_text(rng)
    elif kind < 0.6:
        found["content"] = None
    elif kind < 0.65:
        found["content"] = 3
    elif kind < 0.9:
        found["content"] = [
            rng.choice([{"type": "text", "text": random_text(rng)}, random_text(rng), {"text": None}, {"type": "x"}, 4])
            for _ in range(rng.randint(0, 3))
        ]
    return found


def test_a_prompt_size_matches_flattening_then_stripping_however_it_is_split():
    rng = random.Random(20261212)
    for _ in range(20_000):
        messages = [random_message(rng) for _ in range(rng.randint(0, 6))]
        cut = rng.randint(0, len(messages))
        joined = PromptSize.of(messages[:cut]).then(PromptSize.of(messages[cut:]))
        assert PromptSize.of(messages).stripped == joined.stripped == oracle(messages), messages


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ([], PromptSize()),
        ([{"role": "user", "content": None}, {"content": 3}, "text"], PromptSize()),
        ([{"content": ""}], PromptSize(1, 6, 0, 1)),  # "user: " keeps only "user:"
        ([{"role": " a", "content": "b 　"}], PromptSize(1, 7, 1, 2)),
        ([{"role": "u", "content": ["x", {"text": "yz"}, {"text": None}]}], PromptSize(2, 9, 0, 0)),
    ],
)
def test_a_prompt_size_counts_chunks_and_the_whitespace_stripping_removes(messages, expected):
    assert PromptSize.of(messages) == expected


def test_every_context_carries_the_size_of_its_flattened_messages():
    rng = random.Random(7)
    store = ConversationStore()
    conversation_id = store.create({}, [])["id"]
    contexts = [EMPTY]
    for turn in range(300):
        parent = rng.choice(contexts)  # branches from any earlier context
        child = parent.extend(random_message(rng) for _ in range(rng.randint(0, 3)))
        contexts.append(child)
        assert child.size.stripped == oracle(child.messages())
        assert child.size == PromptSize.of(child.messages())
        said = [message for message in (random_message(rng) for _ in range(2)) if isinstance(message, dict)]
        store.append(conversation_id, [({"id": f"msg_{turn}_{n}"}, message) for n, message in enumerate(said)])
        if turn % 50 == 49:
            listed = must(store.page(conversation_id, limit=1, order="desc")).data
            if listed:
                store.delete_item(conversation_id, listed[0]["id"])
        found = must(store.context(conversation_id))
        assert found.size.stripped == oracle(found.messages())
