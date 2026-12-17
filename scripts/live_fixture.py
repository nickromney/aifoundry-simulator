"""Turn the output of scripts/live_capture.sh into one sanitised test fixture.

    python scripts/live_fixture.py OUT_DIR tests/fixtures/live_responses.json
    python scripts/live_fixture.py OUT_V1_DIR tests/fixtures/live_v1.json    # from live_capture_v1.sh
    python scripts/live_fixture.py GUARDRAIL_DIR tests/fixtures/live_guardrails.json  # Resource Manager GETs

    python scripts/live_fixture.py --stable-ids --framing OUT_DIR fixture.json  # for new captures

Ids, request ids, encrypted reasoning and padding are replaced, timestamps
are zeroed, and only the headers named here are kept: the others identify the
tenant, the gateway or the cluster. Read the result before committing it.

By default every id of one kind becomes the same value (``resp_id``), which is
how the committed fixtures were made and still reproduce. ``--stable-ids``
gives each distinct id its own pseudonym instead (``resp_1``, ``resp_2``, in
order of appearance across the whole capture), so a test can check which
response, item or call an id points at. ``--framing`` keeps, for each stream,
every event's ``event:`` label and how many ``[DONE]`` lines it had, which the
default parse drops; neither holds anything that identifies the caller.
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
    r"|apim-request-id|x-ms-client-request-id|x-request-id|x-ms-region"
)
ID = re.compile(r"\b(resp|msg|rs|fc|call|conv)_[0-9A-Za-z]{16,}\b")
CHAT_ID = re.compile(r"\bchatcmpl-[0-9A-Za-z]{16,}\b")
PRINCIPAL = re.compile(r"principal `[^`]+`")
REQUEST_ID = re.compile(r"\b[0-9a-f]{32}\b|\b[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b")
TRACE = re.compile(r"\b00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}\b")
# Azure region names, as error messages spell them.
REGION = re.compile(
    r"\b(?:in )(?:[a-z]+(?:central|north|south|east|west)[a-z0-9]*|[A-Z][a-z]+ (?:Central|North|South|East|West))\b"
)
# A project's error names the resource and the project: "in project RESOURCE@PROJECT@AML".
PROJECT = re.compile(r"\bin project \S+@\S+")
REPLACED = {
    "encrypted_content": "encrypted",
    "obfuscation": "padding",
    "created_at": 0,
    "completed_at": 0,
    "created": 0,
    "serving_pipereplica": "replica",
}


class Pseudonyms:
    """One stable pseudonym per distinct id, numbered per kind in order of appearance."""

    def __init__(self) -> None:
        self.seen: dict[str, str] = {}
        self.counts: dict[str, int] = {}

    def __call__(self, match: re.Match[str]) -> str:
        found = match.group(0)
        if set(found.partition("_")[2]) == {"0"}:
            # An id a probe made up, whose full length decides how the service answers.
            return found
        if found not in self.seen:
            kind = match.group(1) if match.re is ID else "chatcmpl"
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.seen[found] = f"{kind}{'-' if kind == 'chatcmpl' else '_'}{self.counts[kind]}"
        return self.seen[found]


def clean(value: Any, ids: Pseudonyms | None = None) -> Any:
    """``value`` with identifying strings replaced; ``ids`` gives each id its own pseudonym instead of one per kind."""
    if isinstance(value, dict):
        return {k: REPLACED[k] if k in REPLACED and v is not None else clean(v, ids) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(item, ids) for item in value]
    if isinstance(value, str):
        value = TRACE.sub("trace-id", value)
        if ids is None:
            value = CHAT_ID.sub("chatcmpl-id", ID.sub(r"\1_id", value))
        else:
            value = CHAT_ID.sub(ids, ID.sub(ids, value))
        value = PRINCIPAL.sub("principal `principal-id`", value)
        value = PROJECT.sub("in project project-name", value)
        return REGION.sub("in region", REQUEST_ID.sub("request-id", value))
    return value


def framing(text: str) -> dict[str, Any]:
    """A stream's framing without its content: each event's label (null if unlabelled) and its [DONE] count."""
    labels: list[str | None] = []
    for block in text.split("\n\n"):
        lines = block.splitlines()
        if any(line.startswith("data: {") for line in lines):
            labels.append(next((line[7:] for line in lines if line.startswith("event: ")), None))
    return {"labels": labels, "done": sum(line == "data: [DONE]" for line in text.splitlines())}


def capture(folder: Path, name: str, ids: Pseudonyms | None = None, *, keep_framing: bool = False) -> dict[str, Any]:
    lines = (folder / f"{name}.headers").read_text().splitlines()
    headers = dict(line.split(": ", 1) for line in lines if ": " in line)
    text = (folder / f"{name}.body").read_text()
    request = json.loads((folder / f"{name}.request.json").read_text())
    path = (folder / f"{name}.path").read_text().strip() if (folder / f"{name}.path").exists() else None
    place = next((place for place in ("project", "root") if (folder / f"{name}.{place}").exists()), None)
    if ids is not None:
        # A request that names an earlier reply's id has to go on naming the same one.
        request, path = clean(request, ids), clean(path, ids)
    found: dict[str, Any] = {
        "request": request,
        "status": int(lines[0].split()[1]),
        **({"path": path} if path else {}),
        **({"method": (folder / f"{name}.method").read_text().strip()} if (folder / f"{name}.method").exists() else {}),
        **({"endpoint": place} if place else {}),
        "headers": {
            k.lower(): "region" if k.lower() == "x-ms-region" else clean(v, ids)
            for k, v in headers.items()
            if KEPT_HEADERS.fullmatch(k.lower())
        },
    }
    if found["headers"].get("content-type", "").startswith("text/event-stream"):
        found["events"] = [clean(json.loads(line[6:]), ids) for line in text.splitlines() if line.startswith("data: {")]
        if keep_framing:
            found["framing"] = framing(text)
    else:
        found["body"] = clean(json.loads(text), ids) if text else None
    # A body that is not JSON is recorded as the string that was sent.
    if (folder / f"{name}.raw").exists():
        found["raw"] = True
    if (folder / f"{name}.header").exists():
        found["sent_header"] = (folder / f"{name}.header").read_text().strip()
    return found


def shorten_vectors(seen: dict[str, Any]) -> None:
    """Keep three numbers of each embedding, and the length of a list of inputs too long to read."""
    body = seen.get("body")
    for item in body.get("data") or [] if isinstance(body, dict) else []:
        if isinstance(item.get("embedding"), list):
            item["embedding"] = item["embedding"][:3]
    request = seen["request"] if isinstance(seen["request"], dict) else {}
    if isinstance(sent := request.get("input"), list) and len(sent) > 100 and isinstance(sent[0], str):
        seen["request"]["input"] = f"<{len(sent)} strings>"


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
    flags = {arg for arg in sys.argv[1:] if arg.startswith("--")}
    unknown = flags - {"--stable-ids", "--framing"}
    if unknown:
        raise SystemExit(f"unknown options: {sorted(unknown)}")
    positional = [arg for arg in sys.argv[1:] if not arg.startswith("--")]
    folder, target = Path(positional[0]), Path(positional[1])
    if (folder / "guardrail.get.json").exists():
        return arm_fixture(folder, target)
    names = sorted(path.name.removesuffix(".request.json") for path in folder.glob("*.request.json"))
    ids = Pseudonyms() if "--stable-ids" in flags else None
    captures = {name: capture(folder, name, ids, keep_framing="--framing" in flags) for name in names}
    # A burst is many copies of one request: keep the refusals' shape once, as "burst" or "chat-burst".
    bursts = {n: n.rsplit("-", 1)[0] for n in names if re.fullmatch(r"(.+-)?burst-\d+", n)}
    kept = {n: c for n, c in captures.items() if n not in bursts}
    for name, group in bursts.items():
        if captures[name]["status"] == 429:
            kept.setdefault(group, captures[name])
    for seen in kept.values():
        shorten_vectors(seen)
    if "tokens" in kept:
        kept["tokens"]["request"]["input"] = f"<{len(kept['tokens']['request']['input'])} characters>"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(kept, indent=1, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
