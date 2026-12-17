"""Responses fields that change nothing in a text simulation, and the refusals of those that would.

Their names and values are the API's, as the openai client has them. What live
does with each is in tests/fixtures/live_refusals.json, and
tests/test_live_refusals.py says where the simulator still differs.
"""

from __future__ import annotations

from typing import Any, get_args

import pytest
from openai.types.responses import ResponseIncludable

from app.responses import INCLUDED_NOTHING, INCLUDES, LABEL_FIELDS, NOT_SIMULATED_FIELDS, NOT_SIMULATED_INCLUDES
from tests.conftest import API_HEADERS, REPO_ROOT, sse_data_events

VARIES = {"id", "created_at", "completed_at", "output"}


PATH = "/openai/v1/responses"


def respond(client, **extra: Any):
    return client.post(PATH, headers=API_HEADERS, json={"model": "gpt-demo", "input": "hello", **extra})


def refusal(response) -> tuple[str, str | None]:
    assert response.status_code == 400, response.text
    return response.json()["error"]["param"], response.json()["error"]["code"]


@pytest.mark.contract("V1-RESPONSES-NO-EFFECT-FIELDS")
@pytest.mark.parametrize("field", LABEL_FIELDS)
def test_a_label_is_taken_and_reported_and_changes_nothing_else(client, field):
    plain, labelled = respond(client).json(), respond(client, **{field: "tenant-7"}).json()
    assert (plain[field], labelled[field]) == (None, "tenant-7")
    assert {key for key in plain if plain[key] != labelled[key]} <= VARIES | {field}
    assert labelled["output_text"] == plain["output_text"]
    stored = client.get(f"{PATH}/{labelled['id']}", headers=API_HEADERS).json()
    assert stored[field] == "tenant-7"
    streamed = sse_data_events(respond(client, stream=True, **{field: "tenant-7"}))
    assert streamed[0]["response"][field] == streamed[-1]["response"][field] == "tenant-7"
    # Every reply reports null when none was sent, so a client can send that back.
    assert respond(client, **{field: None}).json()[field] is None
    assert refusal(respond(client, **{field: 7})) == (field, "invalid_type")
    longest = LABEL_FIELDS[field]
    assert respond(client, **{field: "a" * longest}).status_code == 200
    for prefix in ("", "/api/projects/demo"):
        sent = {"model": "gpt-demo", "input": "hello", field: "a" * (longest + 1)}
        refused = client.post(prefix + PATH, headers=API_HEADERS, json=sent)
        assert refusal(refused) == (field, "string_above_max_length")


@pytest.mark.contract("V1-RESPONSES-NO-EFFECT-FIELDS")
def test_truncation_is_taken_and_reported(client):
    for sent, reported in (("auto", "auto"), ("disabled", "disabled"), (None, "disabled")):
        assert respond(client, truncation=sent).json()["truncation"] == reported
    assert refusal(respond(client, truncation="middle")) == ("truncation", "invalid_value")
    for wrong in (1, ["auto"]):
        assert refusal(respond(client, truncation=wrong)) == ("truncation", None)


@pytest.mark.contract("V1-RESPONSES-NO-EFFECT-FIELDS")
def test_include_is_taken_for_what_a_text_answer_never_has(client):
    assert {*INCLUDED_NOTHING, *NOT_SIMULATED_INCLUDES} == set(INCLUDES) == set(get_args(ResponseIncludable))
    plain = respond(client).json()
    for sent in (None, [], list(INCLUDED_NOTHING)):
        answered = respond(client, include=sent).json()
        assert answered.keys() == plain.keys() and answered["output_text"] == plain["output_text"]
    for value in NOT_SIMULATED_INCLUDES:
        refused = respond(client, include=[INCLUDED_NOTHING[0], value])
        assert refusal(refused) == ("include[1]", "parameter_not_supported")
        assert f"'{value}'" in refused.json()["error"]["message"]
    for wrong in ("reasoning.encrypted_content", {}, 1):
        assert refusal(respond(client, include=wrong)) == ("include", None)
    assert refusal(respond(client, include=["nothing"])) == ("include[0]", "invalid_value")
    for wrong in (1, None, []):
        assert refusal(respond(client, include=[wrong])) == ("include[0]", None)


@pytest.mark.contract("V1-RESPONSES-NO-EFFECT-FIELDS")
def test_a_refused_text_names_the_field_at_fault(client):
    plain = {"format": {"type": "text"}, "verbosity": "medium"}
    for taken in ({}, {"verbosity": "medium"}, {"verbosity": None}, {"format": None}, plain):
        answered = respond(client, text=taken)
        assert answered.status_code == 200 and answered.json()["text"] == plain, taken
    for value in ("low", "high"):
        answered = respond(client, text={"verbosity": value}).json()
        assert answered["text"] == {**plain, "verbosity": value}
        assert client.get(f"{PATH}/{answered['id']}", headers=API_HEADERS).json()["text"] == answered["text"]
        streamed = sse_data_events(respond(client, stream=True, text={"verbosity": value}))
        assert streamed[-1]["response"]["text"]["verbosity"] == value
    for value in ("loud", 3, ["low"]):
        assert refusal(respond(client, text={"verbosity": value})) == ("text.verbosity", None)
    for prefix in ("", "/api/projects/demo"):
        sent = {"model": "gpt-demo", "input": "hello", "text": {"tone": "dry"}}
        refused = client.post(prefix + PATH, headers=API_HEADERS, json=sent)
        assert refusal(refused) == ("text.tone", "unknown_parameter")
        assert ("request_id" in refused.json()["error"]) == bool(prefix)
    for wrong in (None, "low", []):
        assert refusal(respond(client, text=wrong)) == ("text", None)
    assert refusal(respond(client, text={"format": {"type": "xml"}})) == ("text.format", None)
    assert refusal(respond(client, text={"format": "text"})) == ("text.format", None)


@pytest.mark.contract("V1-RESPONSES-NO-EFFECT-FIELDS")
def test_the_docs_list_what_is_still_refused(client):
    listed = (REPO_ROOT / "docs" / "MODEL-SERVING.md").read_text(encoding="utf-8").partition("## Smaller v1 inputs")[2]
    section = listed.partition("\n## ")[0]
    for field in NOT_SIMULATED_FIELDS:
        assert refusal(respond(client, **{field: None})) == (field, "parameter_not_supported")
    for name in (*NOT_SIMULATED_FIELDS, *NOT_SIMULATED_INCLUDES, *LABEL_FIELDS, "truncation"):
        assert f"`{name}`" in section, name
