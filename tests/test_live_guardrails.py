"""The simulator's content filters and blocklists, against a live guardrail and blocklist.

tests/fixtures/live_guardrails.json holds Resource Manager's GETs of a guardrail
(raiPolicies), a blocklist and its items, created on 11 December 2026 attached to
no deployment and then deleted (docs/LIVE-CAPTURE.md, Part C). The simulator's
management resources keep the config file's flat shape (ADR 0002), so this
holds them to the live controls through a translation, and names each live
control the flat shape cannot hold.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ADMIN_HEADERS

LIVE: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "live_guardrails.json").read_text())
MANAGEMENT = "/foundry/management"
CATEGORY = {"Hate": "hate", "Sexual": "sexual", "Violence": "violence", "Selfharm": "self_harm"}
LEVEL = {"Low": "low", "Medium": "medium", "High": "high"}

# Live controls the simulator's content filter cannot hold, as (control, source): it
# never detects indirect attacks or protected material, so annotating them has no effect.
NOT_EXPRESSIBLE = {
    ("Indirect Attack", "Prompt"),
    ("Protected Material Text", "Completion"),
    ("Protected Material Code", "Completion"),
}


def level(entry: dict[str, Any]) -> str:
    """A harm category entry as a simulator level: annotate only is ``off``, which reports and never blocks."""
    return LEVEL[entry["severityThreshold"]] if entry["enabled"] and entry["blocking"] else "off"


def translate(policy: dict[str, Any]) -> tuple[dict[str, Any], set[tuple[str, str]]]:
    """A live guardrail as a simulator content filter body, and the controls left over."""
    filters = policy["properties"]["contentFilters"]
    body: dict[str, Any] = {
        "categories": {},
        "output_categories": {},
        "prompt_shield": False,
        "prompt_shield_blocking": True,
        "blocklists": [],
        "output_blocklists": [],
        "annotate_blocklists": [],
    }
    left: set[tuple[str, str]] = set()
    for f in filters:
        if f["name"] in CATEGORY:
            side = "categories" if f["source"] == "Prompt" else "output_categories"
            body[side][CATEGORY[f["name"]]] = level(f)
        elif f["name"] == "Jailbreak":
            body["prompt_shield"], body["prompt_shield_blocking"] = f["enabled"], f["blocking"]
        else:
            left.add((f["name"], f["source"]))
    # The reply's levels are overrides: keep only those that differ from the prompt's.
    body["output_categories"] = {
        name: value for name, value in body["output_categories"].items() if body["categories"][name] != value
    }
    for entry in policy["properties"]["customBlocklists"]:
        if not entry["blocking"]:
            body["annotate_blocklists"].append(entry["blocklistName"])
        else:
            body["blocklists" if entry["source"] == "Prompt" else "output_blocklists"].append(entry["blocklistName"])
    return body, left


@pytest.mark.contract("MGMT-GUARDRAIL-LIVE-SHAPE")
def test_a_live_guardrail_maps_onto_a_content_filter_except_the_listed_controls(client):
    blocklist = LIVE["blocklist"]
    put = client.put(
        f"{MANAGEMENT}/blocklists/{blocklist['name']}",
        headers=ADMIN_HEADERS,
        json={"description": blocklist["properties"]["description"]},
    )
    assert put.status_code in (200, 201), put.text
    body, left = translate(LIVE["guardrail"])
    assert left == NOT_EXPRESSIBLE
    stored = client.put(f"{MANAGEMENT}/content-filters/captured", headers=ADMIN_HEADERS, json=body)
    assert stored.status_code in (200, 201), stored.text
    got = client.get(f"{MANAGEMENT}/content-filters/captured", headers=ADMIN_HEADERS).json()
    assert got["categories"] == {"hate": "medium", "sexual": "high", "violence": "off", "self_harm": "medium"}
    assert got["output_categories"] == {"violence": "high"}
    assert (got["prompt_shield"], got["prompt_shield_blocking"]) == (True, True)
    assert (got["blocklists"], got["output_blocklists"], got["annotate_blocklists"]) == (
        ["tmpcapture"],
        [],
        ["tmpcapture"],
    )


@pytest.mark.contract("MGMT-GUARDRAIL-LIVE-SHAPE")
def test_live_blocklist_items_map_onto_simulator_items(client):
    name = LIVE["blocklist"]["name"]
    client.put(f"{MANAGEMENT}/blocklists/{name}", headers=ADMIN_HEADERS, json={})
    for item in LIVE["blocklist-items"]["value"]:
        live = item["properties"]
        path = f"{MANAGEMENT}/blocklists/{name}/items/{item['name']}"
        put = client.put(path, headers=ADMIN_HEADERS, json={"text": live["pattern"], "is_regex": live["isRegex"]})
        assert put.status_code in (200, 201), put.text
        got = client.get(path, headers=ADMIN_HEADERS).json()
        assert (got["item_id"], got["text"], got["is_regex"]) == (item["name"], live["pattern"], live["isRegex"])


def test_the_recorded_guardrail_has_the_fields_the_translation_reads():
    """If Azure renames a field, the translation above silently stops reading it."""
    properties = LIVE["guardrail"]["properties"]
    assert properties.keys() == {"basePolicyName", "contentFilters", "customBlocklists", "mode"}
    for f in properties["contentFilters"]:
        expected = {"action", "blocking", "enabled", "name", "source"}
        assert f.keys() - {"severityThreshold"} == expected
        assert ("severityThreshold" in f) == (f["name"] in CATEGORY)
    assert {f["name"] for f in properties["contentFilters"]} == {
        *CATEGORY,
        "Jailbreak",
        "Indirect Attack",
        "Protected Material Text",
        "Protected Material Code",
    }
    for entry in properties["customBlocklists"]:
        assert entry.keys() == {"blocking", "blocklistName", "source"}
    assert LIVE["blocklist-items"]["value"][0]["properties"].keys() == {"isRegex", "pattern"}
