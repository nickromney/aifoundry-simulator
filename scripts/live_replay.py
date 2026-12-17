"""Send the recorded live requests to a running simulator and compare its answers with the recorded ones.

    python scripts/live_replay.py --write-config FILE   # the deployments the recordings were made against
    python scripts/live_replay.py http://localhost:8020

tests/test_live_surface_replies.py runs the same comparison inside the test
process. Against a container it also covers what that skips: the image, the
server, HTTP parsing and the config file on disk (``make replay``).

A refusal has to be the live one, field for field. An answer is a model's, so
it is compared where the service decides: the status, how the tools and the
format are reported, which items a page holds and where PII was found.
Every header name a recording holds has to be on the simulator's answer too,
and an id, region or rate header it does not hold must not be.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.live_fixture import clean

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
SURFACES: dict[str, Any] = json.loads((FIXTURES / "live_surfaces.json").read_text())
ROUTES: dict[str, Any] = json.loads((FIXTURES / "live_routes.json").read_text())
LAST: dict[str, Any] = json.loads((FIXTURES / "live_last.json").read_text())
SCHEMA: dict[str, Any] = json.loads((FIXTURES / "live_schema.json").read_text())

KEY = "replay-key"
PROJECT = "/api/projects/demo"
# The recorded headers the simulator never sends, and why.
HEADERS_NOT_SIMULATED = {"openai-processing-ms": "the live service's own timing"}
REQUEST_IDS = ("apim-request-id", "x-ms-client-request-id")
# Sent on some replies and not others, so an answer without one live had, or with one it had not, is a difference.
# These and every x-ratelimit- header.
SOMETIMES = (*REQUEST_IDS, "x-request-id", "x-ms-region")
# Each needs a state of its own, and has its own test in tests/test_live_surface_replies.py.
SEPARATE = {
    "5e-too-many": "a deployment that has used its tokens",
    "9e-too-many": "the same",
    "4p-stored-cut": "a stored answer long enough for its budget to cut",
    "8-turn-second": "the response the request before it made",
    "8-items-limit-negative": "the same response",
    # Lists of what the account has stored, which the simulator does not have.
    "8-method-get-v1": "stored chat completions",
    "8-method-get-responses": "stored responses, and a token that may not list them",
}
# Live found a date in the word "Now" of the second document. The simulator detects no dates, so
# tests/test_live_surface_replies.py compares the first document of each.
SEPARATE |= {
    name: "a date, which the simulator does not detect"
    for name, seen in LAST.items()
    if "9-language" in name and seen["status"] == 200
}
TOKENS = {"7-token-opaque": "not-a-token", "7-token-jwt": "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln"}


def config() -> dict[str, Any]:
    """Deployments named and modelled as the live ones were, with Entra on so a JWT is read as one.

    Each is limited, as every live deployment is, so its answers have the rate headers; a whole run stays far under.
    """
    chat = {"kind": "chat", "latency_ms": 0, "tokens_per_minute": 10_000_000, "requests_per_minute": 60_000}
    return {
        "name": "live-replay",
        "auth": {
            "allow_anonymous": False,
            "api_keys": [KEY],
            "admin_keys": ["replay-admin"],
            "entra": {
                "enabled": True,
                "audiences": ["https://ai.azure.com"],
                "trusted_issuers": [{"issuer": "https://issuer.test", "jwks_uri": "https://issuer.test/jwks"}],
            },
        },
        "deployments": [
            {"name": "gpt-6.1-terra", "model": "gpt-6.1-terra", **chat},
            {"name": "gpt-5.6-luna", "model": "gpt-5.6-luna", **chat},
            {
                "name": "text-embedding-3-small",
                "model": "text-embedding-3-small",
                "model_version": "1",
                "kind": "embeddings",
                "tokens_per_minute": 10_000_000,
            },
        ],
    }


def send(client: Any, name: str, seen: dict[str, Any], path: str | None = None) -> Any:
    place = seen.get("endpoint") or ("project" if name.startswith("2-project-") else "account")
    base = {"root": "", "project": f"{PROJECT}/openai/v1", "account": "/openai/v1"}[place]
    token = next((token for prefix, token in TOKENS.items() if name.startswith(prefix)), None)
    headers = {"authorization": f"Bearer {token}"} if token else {"api-key": KEY}
    method = seen.get("method", "POST")
    body = {} if method == "GET" else {"json": seen["request"]}
    return client.request(method, f"{base}{path or seen['path']}", headers=headers, **body)


def paging_ids(client: Any) -> dict[str, str]:
    """The recorded response's id and its items', each with the simulator's own for the same one."""
    created = send(client, "4-create", SURFACES["4-create"]).json()["id"]
    recorded = SURFACES["4p-all"]["path"].split("/")[2]
    listed = client.request(
        "GET", f"/openai/v1/responses/{created}/input_items?limit=100", headers={"api-key": KEY}
    ).json()["data"]
    live = SURFACES["4p-all"]["body"]["data"]
    return {recorded: created} | {theirs["id"]: ours["id"] for theirs, ours in zip(live, listed, strict=True)}


def _renamed(path: str, ids: dict[str, str]) -> str:
    return re.sub(r"\b(?:resp|msg)_\w+", lambda found: ids.get(found[0], found[0]), path)


def _decided(body: dict[str, Any], *, project: bool) -> Any:
    """The part of a 200's body the service decides, rather than the model."""
    if "results" in body:
        entities = [
            (
                document["id"],
                document["redactedText"],
                # A detector's confidence is its own.
                [{k: v for k, v in e.items() if k not in ("confidenceScore", "tags")} for e in document["entities"]],
                [[tag["name"] for tag in e.get("tags", [])] for e in document["entities"]],
            )
            for document in body["results"]["documents"]
        ]
        return {"entities": entities, "errors": body["results"]["errors"]}
    if body.get("object") == "list" and "has_more" in body:
        texts = [item["content"][0]["text"] for item in body["data"]]
        return {"texts": texts, "has_more": body["has_more"], "empty": body["first_id"] is None}
    if body.get("object") == "response":
        kept = ("tools", "text", "tool_choice", "previous_response_id")
        # A project's JSON reply leaves some fields out.
        return {field: body.get(field) for field in kept[: 2 if project else None]}
    if body.get("object") == "list":
        return {"vectors": len(body["data"]), "free": body["usage"]["total_tokens"] == 0}
    return {"fields": sorted(body)} if "categoriesAnalysis" in body else {"object": body.get("object")}


def sometimes(headers: Any) -> set[str]:
    """The names in ``headers`` of those live sent on some replies only."""
    return {name for name in map(str.lower, headers) if name in SOMETIMES or name.startswith("x-ratelimit-")}


def difference(client: Any, name: str, seen: dict[str, Any], ids: dict[str, str]) -> str | None:
    """How the simulator's answer to one recorded request differs from the live one, or None."""
    response = send(client, name, seen, _renamed(seen["path"], ids))
    if response.status_code != seen["status"]:
        return f"status {response.status_code}, live {seen['status']}: {response.text[:200]}"
    for header in ("content-type", "x-ms-error-code", "x-ms-served-model"):
        if header == "content-type" and header not in seen["headers"]:
            continue  # Live's own omission, on one 404.
        if _media(response.headers, header) != _media(seen["headers"], header):
            return f"{header} {response.headers.get(header)!r}, live {seen['headers'].get(header)!r}"
    missing = seen["headers"].keys() - HEADERS_NOT_SIMULATED.keys() - {name.lower() for name in response.headers}
    extra = sorted(sometimes(response.headers) - seen["headers"].keys())
    if missing or extra:
        return f"headers live sent and this did not: {sorted(missing)}; the reverse: {extra}"
    if "body" not in seen:
        return None
    if seen["body"] is None:
        return None if not response.content else f"a body, live none: {response.text[:200]}"
    ours, live = response.json(), seen["body"]
    if seen["status"] == 200:
        project = seen.get("endpoint") == "project" or name.startswith("2-project-")
        ours, live = _decided(ours, project=project), _decided(live, project=project)
    else:
        ours = clean(ours)
        live = clean(live)
    return None if ours == live else f"{json.dumps(ours, sort_keys=True)}\n    live {json.dumps(live, sort_keys=True)}"


def _media(headers: Any, name: str) -> str | None:
    value = headers.get(name)
    return value.partition(";")[0] if value else None


def recorded() -> dict[str, dict[str, Any]]:
    """Every recorded request both runs send."""
    return {**SCHEMA, **{name: seen for name, seen in {**SURFACES, **ROUTES, **LAST}.items() if name not in SEPARATE}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("base_url", nargs="?", default="http://localhost:8020")
    parser.add_argument("--write-config", type=Path, metavar="FILE")
    options = parser.parse_args()
    if options.write_config:
        options.write_config.write_text(json.dumps(config(), indent=2) + "\n")
        return 0
    with httpx.Client(base_url=options.base_url, timeout=30) as client:
        ids = paging_ids(client)
        found = {name: difference(client, name, seen, ids) for name, seen in recorded().items()}
    for name, problem in found.items():
        if problem:
            print(f"{name}: {problem}")
    wrong = sum(problem is not None for problem in found.values())
    print(f"{len(found) - wrong} of {len(found)} recorded live requests answered alike at {options.base_url}")
    return 1 if wrong else 0


if __name__ == "__main__":
    raise SystemExit(main())
