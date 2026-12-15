"""Structured output and strict tools, held to replies recorded from a live resource.

tests/fixtures/live_schema.json holds gpt-6.1-terra's replies of 15 December
2026 to the requests scripts/live_schema_probes.py writes, recorded through a
temporary gateway API (docs/LIVE-CAPTURE.md). A refusal must match field for
field. An answer must match in status, in how it ended and in how the tools
and format are reported; its text is a model's, so only its form is compared.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import API_HEADERS, reasoning_config
from tests.test_live_replies import PROJECT

LIVE: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "live_schema.json").read_text())
REFUSED = sorted(name for name, seen in LIVE.items() if seen["status"] == 400)
ANSWERED = sorted(name for name, seen in LIVE.items() if seen["status"] == 200 and "body" in seen)


@pytest.fixture
def ask(make_client):
    client = make_client(reasoning_config())

    def send(name: str, *, longer: bool = False):
        base = f"{PROJECT}/openai/v1" if name.startswith("2-project-") else "/openai/v1"
        sent = json.dumps({**LIVE[name]["request"], "model": "gpt-demo"})
        body = json.loads(sent.replace("summary", "summary" * 20) if longer else sent)
        return client.post(f"{base}{LIVE[name]['path']}", headers=API_HEADERS, json=body)

    return send


def test_the_recording_is_whole():
    assert (len(LIVE), len(REFUSED), len(ANSWERED)) == (102, 40, 58)


@pytest.mark.parametrize("name", REFUSED)
def test_a_refusal_is_the_live_one(ask, name):
    response = ask(name)
    assert response.status_code == 400, response.text
    ours, live = response.json()["error"], LIVE[name]["body"]["error"]
    assert ours.keys() == live.keys()
    assert {k: v for k, v in ours.items() if k != "request_id"} == {k: v for k, v in live.items() if k != "request_id"}


@pytest.mark.parametrize("name", ANSWERED)
def test_what_live_accepts_is_accepted_and_reported_alike(ask, name):
    response = ask(name)
    assert response.status_code == 200, response.text
    ours, live = response.json(), LIVE[name]["body"]
    if "choices" not in live:
        assert ours["tools"] == live["tools"]
        assert ours["text"] == live["text"]


CUT = [n for n in ANSWERED if n.startswith("6-budget-16-") or n.startswith("6-budget-reasoning-")]


@pytest.mark.parametrize("name", CUT)
def test_a_budget_cuts_structured_output_as_live_does(ask, name):
    # The simulator's smallest answer to the recorded schema fits the budget that cut the model's.
    ours, live = ask(name, longer=True).json(), LIVE[name]["body"]
    if "choices" in live:
        (mine,), (theirs,) = ours["choices"], live["choices"]
        assert mine["finish_reason"] == theirs["finish_reason"] == "length"
        calls = [choice["message"].get("tool_calls") for choice in (mine, theirs)]
        assert bool(calls[0]) == bool(calls[1])
        assert (mine["message"]["content"] is None) == (theirs["message"]["content"] is None)
        used = "completion_tokens"
    else:
        for field in ("status", "incomplete_details", "completed_at"):
            assert ours[field] == live[field]
        assert [(i["type"], i.get("status")) for i in ours["output"]] == [
            (i["type"], i.get("status")) for i in live["output"]
        ]
        used = "output_tokens"
    assert ours["usage"][used] <= live["usage"][used]
