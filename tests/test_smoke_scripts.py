"""The core smoke script agrees with the app: ``make smoke`` needs a running stack, so the gate runs it in-process."""

from __future__ import annotations

import importlib
import json

from tests.conftest import EXAMPLE_CONFIG, REPO_ROOT


def test_the_core_smoke_passes_against_the_shipped_config(make_client, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    # The app is already up: a failed check is a failure, not something to wait for.
    monkeypatch.setenv("SMOKE_FOUNDRY_ATTEMPTS", "1")
    common = importlib.import_module("smoke_common")
    foundry = importlib.import_module("smoke_foundry")
    config = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
    for deployment in config["deployments"]:
        deployment["latency_ms"] = 0
    http = make_client(config)
    monkeypatch.setattr(common, "client", lambda: http)
    monkeypatch.setattr(foundry, "client", lambda: http)

    assert foundry.main() == 0
