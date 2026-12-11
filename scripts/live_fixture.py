"""Turn the output of scripts/live_capture.sh into one sanitised test fixture.

    python scripts/live_fixture.py OUT_DIR tests/fixtures/live_responses.json
    python scripts/live_fixture.py OUT_V1_DIR tests/fixtures/live_v1.json    # from live_capture_v1.sh
    python scripts/live_fixture.py GUARDRAIL_DIR tests/fixtures/live_guardrails.json  # Resource Manager GETs

Ids, request ids, encrypted reasoning and padding are replaced, timestamps
are zeroed, and only the headers named here are kept: the others identify the
tenant, the gateway or the cluster. Read the result before committing it.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

KEPT_HEADERS = re.compile(
    r"content-type|retry-after|retry-after-ms|x-ms-served-model|openai-processing-ms|x-ms-error-code"
    r"|x-ratelimit-(limit|remaining|reset|renewalperiod)-(requests|tokens)"
)
ID = re.compile(r"\b(resp|msg|rs|fc|call)_[0-9A-Za-z]{16,}\b")
CHAT_ID = re.compile(r"\bchatcmpl-[0-9A-Za-z]{16,}\b")
PRINCIPAL = re.compile(r"principal `[^`]+`")
REQUEST_ID = re.compile(r"\b[0-9a-f]{32}\b|\b[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")
# Azure region names, as error messages spell them.
REGION = re.compile(r"\b(?:in )[a-z]+(?:central|north|south|east|west)[a-z0-9]*\b")
REPLACED = {
    "encrypted_content": "encrypted",
    "obfuscation": "padding",
    "created_at": 0,
    "completed_at": 0,
    "created": 0,
    "serving_pipereplica": "replica",
}


def clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: REPLACED[k] if k in REPLACED and v is not None else clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, str):
        value = PRINCIPAL.sub("principal `principal-id`", CHAT_ID.sub("chatcmpl-id", ID.sub(r"\1_id", value)))
        return REGION.sub("in region", REQUEST_ID.sub("request-id", value))
    return value


def capture(folder: Path, name: str) -> dict[str, Any]:
    lines = (folder / f"{name}.headers").read_text().splitlines()
    headers = dict(line.split(": ", 1) for line in lines if ": " in line)
    text = (folder / f"{name}.body").read_text()
    found: dict[str, Any] = {
        "request": json.loads((folder / f"{name}.request.json").read_text()),
        "status": int(lines[0].split()[1]),
        **({"path": (folder / f"{name}.path").read_text().strip()} if (folder / f"{name}.path").exists() else {}),
        "headers": {k.lower(): v for k, v in headers.items() if KEPT_HEADERS.fullmatch(k.lower())},
    }
    if found["headers"].get("content-type", "").startswith("text/event-stream"):
        found["events"] = [clean(json.loads(line[6:])) for line in text.splitlines() if line.startswith("data: {")]
    else:
        found["body"] = clean(json.loads(text))
    return found


ARM_ID = re.compile(r"/subscriptions/[^/]+/resourceGroups/[^/]+/providers/Microsoft\.CognitiveServices/accounts/[^/']+")
ARM_REPLACED = {
    "etag": '"etag"',
    "createdAt": "2026-12-11T00:00:00Z",
    "lastModifiedAt": "2026-12-11T00:00:00Z",
    "createdBy": "user@example.com",
    "lastModifiedBy": "user@example.com",
}


def arm_clean(value: Any) -> Any:
    """A Resource Manager body with the subscription, group, account, etag and caller replaced."""
    if isinstance(value, dict):
        return {k: ARM_REPLACED.get(k, arm_clean(v)) if k in ARM_REPLACED else arm_clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [arm_clean(item) for item in value]
    if isinstance(value, str):
        return ARM_ID.sub(
            "/subscriptions/sub/resourceGroups/rg/providers/Microsoft.CognitiveServices/accounts/account", value
        )
    return value


def arm_fixture(folder: Path, target: Path) -> int:
    kept = {path.stem.removesuffix(".get").removesuffix(".list"): path for path in sorted(folder.glob("*.json"))}
    found = {name: arm_clean(json.loads(path.read_text())) for name, path in kept.items() if name != "observations"}
    notes = json.loads((folder / "observations.json").read_text())
    found["missing"] = arm_clean(notes["missing_rai_policy_get"])
    found["item_get"] = notes["single_blocklist_item_get"]["observed"]
    target.write_text(json.dumps(found, indent=1, ensure_ascii=False) + "\n")
    return 0


def main() -> int:
    folder, target = Path(sys.argv[1]), Path(sys.argv[2])
    if (folder / "guardrail.get.json").exists():
        return arm_fixture(folder, target)
    names = sorted(path.name.removesuffix(".request.json") for path in folder.glob("*.request.json"))
    captures = {name: capture(folder, name) for name in names}
    # A burst is many copies of one request: keep the refusals' shape once, as "burst" or "chat-burst".
    bursts = {n: n.rsplit("-", 1)[0] for n in names if re.fullmatch(r"(.+-)?burst-\d+", n)}
    kept = {n: c for n, c in captures.items() if n not in bursts}
    for name, group in bursts.items():
        if captures[name]["status"] == 429:
            kept.setdefault(group, captures[name])
    if "tokens" in kept:
        kept["tokens"]["request"]["input"] = f"<{len(kept['tokens']['request']['input'])} characters>"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(kept, indent=1, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
