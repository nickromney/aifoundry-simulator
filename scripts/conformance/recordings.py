"""The recorded live replies (tests/fixtures/live_*.json), held to the same contracts.

A deviation the service was itself recorded making is not the simulator's
mistake: the published document and the service disagree there. This finds
which those are, from the recordings already in the repository. It sends
nothing anywhere.

The recordings are of one account in December 2026 and cover some operations
only. A deviation that no recording shows may still be the service's own.
"""

from __future__ import annotations

import functools
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from starlette.testclient import TestClient

from scripts.conformance.operations import CALLS, SURFACES
from scripts.conformance.suite import Area, Subject, judge_chunks, judge_events, rate_headers, retry_header

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
FILES = ("live_v1", "live_responses", "live_routes", "live_surfaces", "live_refusals", "live_last", "live_schema")
PROJECT = "/api/projects/demo/openai/v1"


async def _nowhere(*_: object) -> None:
    raise AssertionError("a recording is read, never sent")


UNSENT = TestClient(_nowhere)


def _url(file: str, name: str, seen: dict[str, Any]) -> str:
    """The path a recording was made at, under the simulator's name for the project."""
    path = seen.get("path", "/responses").partition("?")[0]
    place = seen.get("endpoint")
    if place is None:
        project = file == "live_responses" or name.startswith(("2-project-", "project-"))
        place = "project" if project else "account"
    return {"root": "", "project": PROJECT, "account": "/openai/v1"}[place] + path


def _matching(method: str, url: str) -> tuple[str, str] | None:
    for name, surface in SURFACES.items():
        for key in CALLS[name]:
            wanted, _, path = key.partition(" ")
            pattern = re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(surface.prefix + path))
            if wanted == method and re.fullmatch(pattern, url):
                return name, key
    return None


def _circumstance(subject: Subject, seen: dict[str, Any]) -> tuple[str, tuple[int, ...]] | None:
    """What was wrong with a recorded request, in the suite's words, and the statuses documented for it."""
    surface, request = subject.surface, seen.get("request")
    version = parse_qs(seen.get("path", "").partition("?")[2]).get("api-version")
    if seen.get("raw"):
        return "body that is not JSON", surface.invalid
    if "api-version" in surface.query and version is None:
        return "no api-version", ()
    if subject.call.names == "model" and isinstance(request, dict):
        if "model" not in request:
            return "body without 'model'", surface.invalid
        if not isinstance(request["model"], str):
            return "wrong type for 'model'", surface.invalid
    return None


def _limits(subject: Subject, area: Area, seen: dict[str, Any]) -> None:
    if subject.call.limited is None or not subject.surface.statuses:
        return
    if seen["status"] == 200:
        rate_headers(area, seen["headers"])
    if seen["status"] == 429:
        retry_header(area, seen["headers"])


def _judge(subject: Subject, seen: dict[str, Any]) -> set[str]:
    area = Area(subject.surface.contract, subject.key, "recording")
    circumstance = _circumstance(subject, seen)
    if circumstance:
        subject.status(area, seen["status"], *circumstance)
    _limits(subject, area, seen)
    if "events" in seen:
        (judge_chunks if subject.key.endswith("chat/completions") else judge_events)(subject, area, seen["events"])
        return area.findings
    success = subject.contract.success(subject.operation).get(seen["status"])
    documented, what = (success, "reply") if success else (subject.failure, "refusal")
    if documented is None:
        return set()
    sent = {name.lower() for name in seen["headers"]}
    # Only the headers a recording keeps can be said to be missing from it.
    kept = [name for name in documented.get("headers", {}) if name in ("x-ms-error-code", "apim-request-id")]
    area.check(*(f"{what} header: no '{name}'" for name in kept if name not in sent))
    if isinstance(seen.get("body"), dict):
        subject.judge(area, subject.contract.body(documented), seen["body"], what)
    return area.findings


@functools.cache
def recorded() -> dict[tuple[str, str], dict[str, str]]:
    """For each operation, every deviation the service was recorded making, and one recording that shows it."""
    found: dict[tuple[str, str], dict[str, str]] = {}
    for file in FILES:
        for name, seen in json.loads((FIXTURES / f"{file}.json").read_text(encoding="utf-8")).items():
            matched = _matching(seen.get("method", "POST"), _url(file, name, seen))
            if matched is None:
                continue
            subject = Subject(UNSENT, SURFACES[matched[0]], matched[1])
            for finding in _judge(subject, seen):
                found.setdefault(matched, {}).setdefault(finding, f"{file}.json {name}")
    return found
