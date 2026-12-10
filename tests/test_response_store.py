"""The response and conversation stores, without HTTP.

`make mutation-gate` holds app.response_store to zero surviving mutants
against this file and tests/test_tools_and_state.py.
"""

from __future__ import annotations

from app.response_store import ConversationStore, ResponseStore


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
        (),
    )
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


def test_a_chain_shares_its_messages_instead_of_copying_them():
    """Each response's context is the previous one's plus its own turn, holding the same message objects."""
    store = ResponseStore()
    context: list[dict] = []
    for turn in range(50):
        context = (
            [*must(store.get(f"resp_{turn - 1}")).context, message(f"turn {turn}")] if turn else [message("turn 0")]
        )
        store.put({"id": f"resp_{turn}"}, [], context)
    first, last = must(store.get("resp_0")).context, must(store.get("resp_49")).context
    assert [m["content"] for m in last] == [f"turn {turn}" for turn in range(50)]
    assert last[0] is first[0]
    assert must(store.get("resp_49")).context is last  # a read hands out the stored tuple, not a copy
    # The caller's list is not the stored one: growing it afterwards changes nothing.
    context.append(message("late"))
    assert len(must(store.get("resp_49")).context) == 50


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
    assert [item["id"] for item in must(store.items(conversation_id))] == ["msg_1", "msg_2", "msg_3"]
    assert [m["content"] for m in must(store.messages(conversation_id))] == ["one", "two", "three"]
    must(store.items(conversation_id))[0]["id"] = "changed by a reader"
    assert must(store.items(conversation_id))[0]["id"] == "msg_1"

    assert store.delete_item(conversation_id, "msg_missing") is None
    assert must(store.delete_item(conversation_id, "msg_2"))["id"] == conversation_id
    assert [item["id"] for item in must(store.items(conversation_id))] == ["msg_1", "msg_3"]
    assert [m["content"] for m in must(store.messages(conversation_id))] == ["one", "three"]

    assert store.delete(conversation_id) is True
    assert store.delete(conversation_id) is False


def test_a_missing_conversation_answers_none_or_false_everywhere():
    store = ConversationStore()
    assert store.get("conv_missing") is None
    assert store.set_metadata("conv_missing", {}) is None
    assert store.items("conv_missing") is None
    assert store.messages("conv_missing") is None
    assert store.append("conv_missing", [entry("msg_1", "one")]) is False
    assert store.delete_item("conv_missing", "msg_1") is None
    assert store.delete("conv_missing") is False


def test_conversation_messages_are_the_stored_ones_in_a_new_list():
    store = ConversationStore()
    conversation_id = store.create({}, [entry("msg_1", "one")])["id"]
    first, second = must(store.messages(conversation_id)), must(store.messages(conversation_id))
    assert first is not second and first[0] is second[0]
    first.append(message("a caller's own turn"))
    assert len(must(store.messages(conversation_id))) == 1
