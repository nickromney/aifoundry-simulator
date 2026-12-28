"""Query limits and cursors on the list routes, over HTTP.

Conversation items and a response's input items page the same way (default
20, 0 to 100, ``order``, ``after``); the request log's limit runs to the log's
capacity and answers in the management envelope. A malformed limit is a
named client error on every one of them, never a 500.
"""

from __future__ import annotations

import pytest

from app.query import parse_limit
from tests.conftest import ADMIN_HEADERS, API_HEADERS

V1 = "/openai/v1"
PROJECT_V1 = "/api/projects/demo/openai/v1"  # Only a project serves conversations, as live.
ABSENT = "conv_" + "0" * 24
REQUESTS = "/foundry/management/requests"
# Malformed limits: blank, a superscript digit (str.isdigit says yes, int says no),
# more digits than int() will read, signed, fractional, spaced and out of range.
MALFORMED = ("", "²", "1" * 5000, "0" * 4999 + "1001", "-1", "+5", "1.5", " 5", "ten")


@pytest.mark.parametrize(
    ("raw", "maximum", "expected"),
    [
        ("1", 100, 1),
        ("100", 100, 100),
        ("101", 100, None),
        ("007", 100, 7),
        ("0" * 5000 + "42", 100, 42),
        ("1000", 1000, 1000),
        ("1001", 1000, None),
        ("9999", 1000, None),
        ("0", 100, None),
        ("", 100, None),
        ("²", 100, None),
        ("٣", 100, None),  # an Arabic-Indic three: a digit, but not a decimal one written in ASCII
        ("1" * 5000, 100, None),
        ("-1", 100, None),
        (" 1", 100, None),
    ],
)
def test_parse_limit_reads_bounded_ascii_decimals(raw, maximum, expected):
    assert parse_limit(raw, maximum) == expected


def _limit_refused(response, sent):
    if sent.isascii() and sent.lstrip("-").isdecimal():
        code, bound, number = (
            "integer_above_max_value",
            "above maximum value. Expected a value <= 100",
            sent.lstrip("0"),
        )
        if sent.startswith("-"):
            code, bound, number = "integer_below_min_value", "below minimum value. Expected a value >= 0", sent
        message = f"Invalid 'limit': integer {bound}, but got {number} instead."
    else:
        code = "invalid_type"
        message = (
            "Invalid type for 'limit': expected an integer, but got a string value that could not be converted "
            "into an integer."
        )
    assert response.status_code == 400, response.text[:200]
    assert response.json() == {
        "error": {"message": message, "type": "invalid_request_error", "param": "limit", "code": code}
    }


NO_ROOM = {"object": "list", "data": [], "has_more": True, "first_id": None, "last_id": None}


def _conversation(client, count):
    created = client.post(
        f"{PROJECT_V1}/conversations",
        headers=API_HEADERS,
        json={"items": [{"role": "user", "content": f"item {n}"} for n in range(min(count, 20))]},
    ).json()
    for start in range(20, count, 20):
        client.post(
            f"{PROJECT_V1}/conversations/{created['id']}/items",
            headers=API_HEADERS,
            json={"items": [{"role": "user", "content": f"item {n}"} for n in range(start, min(count, start + 20))]},
        )
    return created["id"]


def _texts(page):
    return [item["content"][0]["text"] for item in page["data"]]


@pytest.mark.contract("V1-CONVERSATIONS")
def test_conversation_item_limits_are_bounded_decimals(client):
    conversation_id = _conversation(client, 3)
    path = f"{PROJECT_V1}/conversations/{conversation_id}/items"
    for bad in MALFORMED + ("101",):
        _limit_refused(client.get(path, params={"limit": bad}, headers=API_HEADERS), bad)
    assert len(client.get(path, params={"limit": "100"}, headers=API_HEADERS).json()["data"]) == 3
    for none in ("0", "000", "-0"):
        assert client.get(path, params={"limit": none}, headers=API_HEADERS).json() == NO_ROOM
    assert _texts(client.get(path, params={"limit": "002"}, headers=API_HEADERS).json()) == ["item 2", "item 1"]
    # A missing conversation outranks a malformed query, and the order is checked before the limit.
    for query in ({"limit": "²"}, {"order": "sideways"}, {"after": "msg_absent"}):
        missing = client.get(f"{PROJECT_V1}/conversations/{ABSENT}/items", params=query, headers=API_HEADERS)
        assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"
    both = client.get(path, params={"order": "sideways", "limit": "²"}, headers=API_HEADERS)
    assert both.status_code == 400 and both.json()["error"]["param"] == "order"
    cursor = client.get(path, params={"limit": "²", "after": "msg_absent"}, headers=API_HEADERS)
    assert cursor.json()["error"]["param"] == "limit"


@pytest.mark.contract("V1-CONVERSATIONS")
def test_conversation_items_page_without_gaps_or_repeats(client):
    conversation_id = _conversation(client, 45)
    path = f"{PROJECT_V1}/conversations/{conversation_id}/items"
    default = client.get(path, headers=API_HEADERS).json()
    assert len(default["data"]) == 20 and default["has_more"] is True
    assert _texts(default)[0] == "item 44"
    for order, expected in (
        ("asc", [f"item {n}" for n in range(45)]),
        ("desc", [f"item {n}" for n in range(44, -1, -1)]),
    ):
        seen, after = [], None
        while True:
            params = {"order": order, "limit": "7", **({"after": after} if after else {})}
            page = client.get(path, params=params, headers=API_HEADERS).json()
            seen += _texts(page)
            assert (page["first_id"], page["last_id"]) == (page["data"][0]["id"], page["data"][-1]["id"])
            if not page["has_more"]:
                break
            after = page["last_id"]
        assert seen == expected
    last = client.get(path, params={"order": "asc", "limit": "100"}, headers=API_HEADERS).json()
    empty = client.get(path, params={"order": "asc", "after": last["last_id"]}, headers=API_HEADERS).json()
    assert empty == {"object": "list", "data": [], "has_more": False, "first_id": None, "last_id": None}

    # A deleted item stops being a cursor; a single read finds the item or names what is missing.
    item_id = last["data"][10]["id"]
    assert client.get(f"{path}/{item_id}", headers=API_HEADERS).json() == last["data"][10]
    client.delete(f"{path}/{item_id}", headers=API_HEADERS)
    gone = client.get(path, params={"after": item_id}, headers=API_HEADERS)
    assert gone.status_code == 404 and gone.json()["error"] == {
        "message": f"No item found with id '{item_id}'",
        "type": "invalid_request_error",
        "param": "after",
        "code": None,
    }
    missing = client.get(f"{path}/{item_id}", headers=API_HEADERS)
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "item_not_found"
    absent = client.get(f"{PROJECT_V1}/conversations/{ABSENT}/items/{item_id}", headers=API_HEADERS)
    assert absent.status_code == 404 and absent.json()["error"]["code"] == "not_found"


def _response_with_inputs(client, count):
    created = client.post(
        f"{V1}/responses",
        headers=API_HEADERS,
        json={"model": "gpt-demo", "input": [{"role": "user", "content": f"input {n}"} for n in range(count)]},
    )
    assert created.status_code == 200, created.text
    return created.json()["id"]


@pytest.mark.contract("V1-RESPONSES-LIFECYCLE")
def test_response_input_items_page_like_the_documented_list(client):
    response_id = _response_with_inputs(client, 21)
    path = f"{V1}/responses/{response_id}/input_items"
    # The reproduction from the review: one item, newest first, and more to come.
    one = client.get(path, params={"limit": "1", "order": "desc"}, headers=API_HEADERS).json()
    assert (_texts(one), one["has_more"]) == (["input 20"], True)
    default = client.get(path, headers=API_HEADERS).json()
    assert (len(default["data"]), default["has_more"], _texts(default)[0]) == (20, True, "input 20")
    assert (default["first_id"], default["last_id"]) == (default["data"][0]["id"], default["data"][-1]["id"])

    for order in ("asc", "desc"):
        seen, after = [], None
        while True:
            params = {"order": order, "limit": "6", **({"after": after} if after else {})}
            page = client.get(path, params=params, headers=API_HEADERS).json()
            seen += _texts(page)
            if not page["has_more"]:
                break
            after = page["last_id"]
        expected = [f"input {n}" for n in range(21)]
        assert seen == (expected if order == "asc" else expected[::-1])

    every = client.get(path, params={"order": "asc", "limit": "100"}, headers=API_HEADERS).json()
    ids = [item["id"] for item in every["data"]]
    assert len(set(ids)) == 21 and every["has_more"] is False
    assert client.get(path, params={"order": "desc", "after": ids[0]}, headers=API_HEADERS).json()["data"] == []
    # Live took ``before`` and paged as though it were not there, whatever it named and beside ``after`` too.
    for before in (ids[0], ids[5], "msg_absent"):
        for rest in ({}, {"after": ids[1]}):
            params = {"order": "asc", "limit": "2", **rest}
            plain = client.get(path, params=params, headers=API_HEADERS).json()
            assert client.get(path, params={**params, "before": before}, headers=API_HEADERS).json() == plain


@pytest.mark.contract("V1-RESPONSES-LIFECYCLE")
def test_response_input_items_refuse_a_bad_query_after_the_missing_response(client):
    response_id = _response_with_inputs(client, 2)
    path = f"{V1}/responses/{response_id}/input_items"
    for bad in MALFORMED + ("101",):
        _limit_refused(client.get(path, params={"limit": bad}, headers=API_HEADERS), bad)
    assert len(client.get(path, params={"limit": "100"}, headers=API_HEADERS).json()["data"]) == 2
    order = client.get(path, params={"order": "newest"}, headers=API_HEADERS)
    assert order.status_code == 400 and order.json()["error"] == {
        "message": "Invalid value: 'newest'. Supported values are: 'asc' and 'desc'.",
        "type": "invalid_request_error",
        "param": "order",
        "code": "invalid_value",
    }
    unknown = client.get(path, params={"after": "msg_absent"}, headers=API_HEADERS)
    assert unknown.status_code == 404 and unknown.json()["error"] == {
        "message": "No item found with id 'msg_absent'",
        "type": "invalid_request_error",
        "param": "after",
        "code": None,
    }
    for query in ({}, {"limit": "²"}, {"order": "newest"}, {"after": "msg_absent"}):
        missing = client.get(f"{V1}/responses/resp_absent/input_items", params=query, headers=API_HEADERS)
        assert missing.status_code == 404, query
        assert missing.json()["error"]["message"] == "Response with id 'resp_absent' not found."
    client.delete(f"{V1}/responses/{response_id}", headers=API_HEADERS)
    assert client.get(path, headers=API_HEADERS).status_code == 404


@pytest.mark.contract("MGMT-REQUEST-LOG")
def test_request_log_limits_are_bounded_decimals(client):
    for bad in MALFORMED + ("0", "00", "1001"):
        refused = client.get(REQUESTS, params={"limit": bad}, headers=ADMIN_HEADERS)
        assert refused.status_code == 422, bad[-8:]
        assert refused.json()["error"] == {
            "code": "InvalidQuery",
            "message": "'limit' must be a whole number from 1 to 1000.",
        }
    for good in ("1", "1000", "0001000", "0" * 5000 + "7"):
        assert client.get(REQUESTS, params={"limit": good}, headers=ADMIN_HEADERS).status_code == 200, good[-8:]


def test_items_sent_with_one_id_are_listed_to_the_end_and_deleted_one_at_a_time(client):
    # A caller names its own function calls. Four of one ID made a list that never ended.
    def call(n):
        return {"type": "function_call", "id": "fc_same", "call_id": f"call_{n}", "name": "f", "arguments": "{}"}

    path = f"{PROJECT_V1}/conversations"
    conversation_id = client.post(path, headers=API_HEADERS, json={"items": [call(0), call(1)]}).json()["id"]
    path = f"{path}/{conversation_id}/items"
    added = client.post(path, headers=API_HEADERS, json={"items": [call(2), call(3)]}).json()["data"]
    assert [item["call_id"] for item in added] == ["call_2", "call_3"]

    seen, query = [], {"limit": 2, "order": "asc"}
    for _ in range(4):
        page = client.get(path, params=query, headers=API_HEADERS).json()
        seen += page["data"]
        if not page["has_more"]:
            break
        query["after"] = page["last_id"]
    assert [item["call_id"] for item in seen] == ["call_0", "call_1", "call_2", "call_3"]
    ids = [item["id"] for item in seen]
    assert len(set(ids)) == 4 and ids[0] == "fc_same"
    # What the POST answered is what the list holds.
    assert [item["id"] for item in added] == ids[2:]

    assert client.delete(f"{path}/fc_same", headers=API_HEADERS).status_code == 200
    left = client.get(path, params={"order": "asc"}, headers=API_HEADERS).json()["data"]
    assert [item["call_id"] for item in left] == ["call_1", "call_2", "call_3"]


@pytest.mark.contract("V1-CONVERSATIONS")
def test_a_message_the_caller_sent_is_listed_as_completed(client):
    """As the contract requires of a conversation's items, and as live listed a response's (live_surfaces.json 4p-all)."""
    message = {"type": "message", "role": "user", "content": "hello"}
    made = client.post(f"{PROJECT_V1}/conversations", headers=API_HEADERS, json={"items": [message]}).json()
    answered = client.post(
        f"{V1}/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": [message]}
    ).json()
    lists = (f"{PROJECT_V1}/conversations/{made['id']}/items", f"{V1}/responses/{answered['id']}/input_items")
    for path in lists:
        assert [item["status"] for item in client.get(path, headers=API_HEADERS).json()["data"]] == ["completed"], path
