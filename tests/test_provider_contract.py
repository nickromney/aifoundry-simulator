"""The management API's contract with the Terraform provider.

contracts/management_resources.json records, for every writable kind, what a
declarative client has to know: the URL, the body fields, which are required,
what the server stores for a field the body omits, and whether it takes an
explicit null. This test derives all of that from the running app and fails
when the file is stale; the provider's Go unit test
(internal/provider/contract_test.go) checks its schema against the same file.
Both run in the gate, so the two sides cannot drift apart without either
talking to the other.

Regenerate with ``make provider-contract``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from app.management_resources import KINDS, Kind
from tests.conftest import ADMIN_HEADERS
from tests.test_management_resources import RESOURCES

CONTRACT_PATH = Path(__file__).parent.parent / "contracts" / "management_resources.json"


def _describe(client, kind: Kind) -> dict[str, Any]:
    url, setup, full, _ = RESOURCES[kind.name]
    if setup is not None:
        setup(client)
    assert set(full) == kind.fields, f"RESOURCES['{kind.name}'] must set every writable field"

    def put(body: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        response = client.put(url, json=body, headers=ADMIN_HEADERS)
        assert response.status_code in (200, 201, 422), response.text
        return response.status_code != 422, response.json()

    required = sorted(name for name in full if not put({k: v for k, v in full.items() if k != name})[0])
    minimal = {name: full[name] for name in required}
    accepted, stored = put(minimal)
    assert accepted, stored

    fields: dict[str, Any] = {}
    for name in sorted(full):
        if name in required:
            fields[name] = {"required": True}
            continue
        takes_null, after_null = put({**minimal, name: None})
        entry: dict[str, Any] = {"required": False, "omitted": stored[name], "accepts_null": takes_null}
        if takes_null:
            entry["null_reads_as"] = after_null[name]
        if isinstance(full[name], dict):
            entry["attributes"] = sorted(full[name])
        fields[name] = entry
    return {"path": kind.path, "fields": fields}


def test_contract_file_matches_the_running_app(make_client):
    actual = {kind.name: _describe(make_client(), kind) for kind in KINDS}
    rendered = json.dumps(actual, indent=2, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_PROVIDER_CONTRACT"):
        CONTRACT_PATH.write_text(rendered, encoding="utf-8")
    if CONTRACT_PATH.read_text(encoding="utf-8") != rendered:
        recorded = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        assert recorded == actual, "contracts/management_resources.json is stale: run `make provider-contract`"
        pytest.fail("contracts/management_resources.json is not in canonical form: run `make provider-contract`")
