"""The scorecard: what the suite found, as CONFORMANCE.md and contracts/azure/conformance.json.

Both come from a run and from nothing else, and a second run writes the same
bytes, so the gate can hold them to the simulator.
"""

from __future__ import annotations

import json
import re
import tempfile
from collections import Counter, defaultdict
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from app.main import create_app
from scripts.conformance import suite, verdicts
from scripts.conformance.contract import AZURE, contract
from scripts.conformance.operations import CONFIG, SURFACES
from scripts.conformance.verdicts import KINDS, Result, Verdict

ROOT = AZURE.parents[1]
MARKDOWN = ROOT / "CONFORMANCE.md"
MACHINE = AZURE / "conformance.json"
MANIFEST: dict[str, Any] = json.loads((AZURE / "manifest.json").read_text(encoding="utf-8"))
SPECS = {spec["name"]: spec for spec in MANIFEST["specs"]}
PAGES = {page["name"]: page["url"] for page in MANIFEST["pages"]}

CONFORMANT, DEVIATIONS, ABSENT = "conformant", "deviations", "not implemented"
MEANING = {
    "gap": "the simulator is wrong or unproven against the contract",
    "limit": "not simulated, and refused openly",
    "doubt": "the contract is contradicted, by itself or by other evidence",
    "recorded": "the live service was recorded doing the same, on this operation or on one beside it",
}


# --- Running ----------------------------------------------------------------


@contextmanager
def simulator() -> Generator[TestClient]:
    """The simulator in this process, with the suite's own deployments."""
    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "foundry.json"
        config.write_text(json.dumps(CONFIG), encoding="utf-8")
        with TestClient(create_app(config), headers=suite.client_headers(), raise_server_exceptions=False) as client:
            yield client


def run() -> list[Result]:
    with simulator() as client:
        results = []
        for name, key in suite.implemented():
            areas = suite.examine(client, name, key)
            results.append(Result(name, key, sum(area.checks for area in areas), areas))
        return results


# --- Citing -----------------------------------------------------------------


def _escaped(part: str) -> str:
    return part.replace("~", "~0").replace("/", "~1")


def _place(name: str, key: str, finding: str) -> str:
    """Where in the document the rule that a finding breaks is, as a JSON pointer."""
    document = contract(name)
    operation = document.operations[key]
    responses = document.raw(operation)["responses"]
    if finding.startswith("refusal"):
        return f"{operation.pointer}/responses/{'default' if 'default' in responses else '4XX'}"
    if finding.startswith(("reply", "stream")):
        return f"{operation.pointer}/responses/{next(code for code in responses if code.startswith('2'))}"
    return f"{operation.pointer}/requestBody" if "requestBody" in document.raw(operation) else operation.pointer


def cited(found: Verdict) -> str:
    """The rule a finding breaks: a page of Microsoft's, or a place in a vendored document."""
    source = next((entry.source for entry in verdicts.register() if entry.id == found.entry), "")
    if source.startswith("http"):
        return source
    if found.finding.startswith(("answer header", "429 header")):
        return PAGES["quota"]
    if re.search(r": status \d+ where", found.finding) and SURFACES[found.contract].statuses:
        return PAGES["errors"]
    return f"{found.contract}.json{source or _place(found.contract, found.operation, found.finding)}"


# --- The scorecard ----------------------------------------------------------


def _entry(result: Result) -> dict[str, Any]:
    found = [verdicts.verdict(result.contract, result.operation, line) for line in result.findings]
    deviations = [
        {"finding": v.finding, "kind": v.kind, "why": v.why, "citation": cited(v), "entry": v.entry} for v in found if v
    ]
    deviations.sort(key=lambda line: (KINDS.index(line["kind"]), line["finding"]))
    return {
        "operation": result.operation,
        "id": contract(result.contract).operations[result.operation].id,
        "status": DEVIATIONS if deviations else CONFORMANT,
        "checks": result.checks,
        "areas": {area.name: area.checks for area in result.areas},
        "deviations": deviations,
    }


def scorecard(results: Iterable[Result]) -> dict[str, Any]:
    entries: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for result in results:
        entries[result.contract].append(_entry(result))
    for name, key in suite.not_implemented():
        operation = contract(name).operations[key]
        entries[name].append({"operation": key, "id": operation.id, "status": ABSENT})
    contracts = {
        name: {
            "title": SPECS[name]["title"],
            "version": SPECS[name]["version"],
            "source": f"{MANIFEST['repository']}/blob/{MANIFEST['commit']}/{SPECS[name]['path']}",
            "totals": _totals(entries[name]),
            "operations": entries[name],
        }
        for name in SURFACES
    }
    everything = [entry for name in SURFACES for entry in entries[name]]
    return {
        "measures": "conformance to Microsoft's published contracts, not to the observed behaviour of the live service",
        "commit": MANIFEST["commit"],
        "totals": _totals(everything),
        "contracts": contracts,
    }


def _totals(entries: list[dict[str, Any]]) -> dict[str, Any]:
    count = Counter(entry["status"] for entry in entries)
    kinds = [{line["kind"] for line in entry.get("deviations", [])} for entry in entries]
    lines = Counter(line["kind"] for entry in entries for line in entry.get("deviations", []))
    return {
        "operations": len(entries),
        CONFORMANT: count[CONFORMANT],
        DEVIATIONS: count[DEVIATIONS],
        ABSENT: count[ABSENT],
        "without a gap": sum(
            1 for entry, k in zip(entries, kinds, strict=True) if entry["status"] != ABSENT and "gap" not in k
        ),
        "checks": sum(entry.get("checks", 0) for entry in entries),
        "deviation lines": {kind: lines[kind] for kind in KINDS},
    }


def headline(card: dict[str, Any]) -> str:
    totals = card["totals"]
    done = totals[CONFORMANT] + totals[DEVIATIONS]
    return (
        f"{done} of {totals['operations']} published operations are implemented: "
        f"{totals[CONFORMANT]} conformant, {totals[DEVIATIONS]} with deviations. "
        f"{totals[ABSENT]} are not implemented."
    )


# --- Markdown ---------------------------------------------------------------


def _table(head: list[str], rows: Iterable[Iterable[Any]]) -> list[str]:
    ruled = [head, ["---"] * len(head), *rows]
    return ["| " + " | ".join(str(cell).replace("|", "\\|") for cell in row) + " |" for row in ruled] + [""]


def _link(citation: str) -> str:
    """A page by its last part; a place in a document as its pointer, beside a link to the vendored file."""
    if citation.startswith("http"):
        return f"[{citation.rstrip('/').rsplit('/', 1)[-1]}]({citation})"
    file, _, pointer = citation.partition("#")
    return f"[{file.removesuffix('.json')}](contracts/azure/specs/{file}) `#{pointer}`"


def _headlines(card: dict[str, Any]) -> list[str]:
    def row(title: str, totals: dict[str, Any]) -> list[Any]:
        done = totals[CONFORMANT] + totals[DEVIATIONS]
        return [
            title,
            totals["operations"],
            done,
            totals[CONFORMANT],
            totals[DEVIATIONS],
            totals[ABSENT],
            totals["checks"],
        ]

    rows = [row(f"[{c['title']}]({c['source']})", c["totals"]) for c in card["contracts"].values()]
    rows.append([f"**{cell}**" for cell in row("All", card["totals"])])
    return _table(
        ["Contract", "Operations", "Implemented", "Conformant", "With deviations", "Not implemented", "Checks"], rows
    )


def _kinds(card: dict[str, Any]) -> list[str]:
    lines = card["totals"]["deviation lines"]
    return _table(["Kind", "What it means", "Lines"], ([f"`{kind}`", MEANING[kind], lines[kind]] for kind in KINDS))


def _gaps(card: dict[str, Any]) -> list[str]:
    """The register's gaps by priority, each with the operations it touches."""
    touched: dict[str, dict[str, None]] = defaultdict(dict)
    citation: dict[str, str] = {}
    for contracted in card["contracts"].values():
        for operation in contracted["operations"]:
            for line in operation.get("deviations", []):
                touched[line["entry"]][operation["operation"]] = None
                citation[line["entry"]] = line["citation"]
    gaps = sorted((entry for entry in verdicts.register() if entry.kind == "gap"), key=lambda entry: entry.priority)
    if not gaps:
        return ["None.", ""]
    return _table(
        ["Priority", "Gap", "Operations", "Rule"],
        ([gap.priority, gap.why, len(touched[gap.id]), _link(citation[gap.id])] for gap in gaps),
    )


def _implemented(contracted: dict[str, Any]) -> list[str]:
    rows = []
    for operation in contracted["operations"]:
        if operation["status"] == ABSENT:
            continue
        count = Counter(line["kind"] for line in operation["deviations"])
        status = "**conformant**" if operation["status"] == CONFORMANT else "deviations"
        rows.append(
            [f"`{operation['operation']}`", status, operation["checks"], *(count[kind] or "" for kind in KINDS)]
        )
    return _table(["Operation", "Status", "Checks", *KINDS], rows)


def _merged(deviations: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """One line for a deviation that several events of a stream carry alike."""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
    for line in deviations:
        event = re.match(r"stream (response\.\S+) (.*)", line["finding"])
        same = (event[2], line["why"], line["citation"]) if event else (line["finding"],)
        groups[same].append(line)
    merged = []
    for lines in groups.values():
        first = lines[0]
        text = first["finding"]
        if len(lines) > 1:
            events = ", ".join(line["finding"].split(" ")[1] for line in lines)
            text = f"stream {text.split(' ', 2)[2]} (in {events})"
        merged.append((text, first))
    return merged


def _deviations(contracted: dict[str, Any]) -> list[str]:
    lines = []
    for operation in contracted["operations"]:
        found = operation.get("deviations", [])
        if not found:
            continue
        lines += [f"<details><summary><code>{operation['operation']}</code>: {len(found)}</summary>", ""]
        for text, line in _merged(found):
            lines.append(f"- `{line['kind']}` ``{text}``: {line['why']}. Rule: {_link(line['citation'])}")
        lines += ["", "</details>", ""]
    return lines


def _absent(contracted: dict[str, Any]) -> list[str]:
    absent = [operation for operation in contracted["operations"] if operation["status"] == ABSENT]
    if not absent:
        return []
    lines = [f"<details><summary>{contracted['title']}: {len(absent)} not implemented</summary>", ""]
    lines += [f"- `{operation['operation']}`" for operation in absent]
    return [*lines, "", "</details>", ""]


INTRODUCTION = """\
# Conformance to Microsoft's published contracts

<!-- Generated by `make conformance`. Do not edit: change the simulator or contracts/azure/deviations.yml. -->

**{headline}**

This holds the simulator to the API contracts Microsoft publishes, vendored at one commit of
[Azure/azure-rest-api-specs]({repository}/tree/{commit}). It is **conformance to the published contract, not to
observed service behaviour**: the suite calls no Azure endpoint and uses no subscription. Conformant means that no
check found a difference, not that every behaviour was checked.

The contract and the live service disagree in places. Where a deviation is one the service was itself recorded making,
in the replies this repository already keeps from one account in December 2026 (`tests/fixtures/live_*.json`), it is
listed as `recorded` and the recording is named. The simulator follows the service there.
"""

METHOD = """\
## How each operation is checked

Every request is built from the vendored document and checked against it before it is sent.

| Area | What is sent | What is held to the contract |
| --- | --- | --- |
| valid requests | a plain body, and tool calls, structured output and other shapes | status, headers, every field of the body |
| request fields | each documented field, one at a time, with a valid value | it is taken, and the reply is still valid |
| query options | each documented query parameter | the same |
| invalid requests | each required field missing, each field with the wrong type, a body that is not JSON | status and error body |
| credentials | no key, and a wrong key | status and error body |
| names and versions | an unknown deployment or resource, an unserved or missing `api-version` | status and error body |
| streaming | `stream: true`, with usage | framing, the end of the stream, event order, every chunk or event |
| rate limits | a deployment with its quota spent | the `x-ratelimit-*` headers, 429 and `retry-after-ms` |
| content filter | a prompt that trips the filter | 400, `content_filter` and the error body |

An undocumented field in a reply counts as a deviation too. A request for an operation that is not implemented has to be
refused, never answered.

Rules that the specifications do not state come from Microsoft Learn:
"""

UNPROVEN = """\
## What this does not show

- That the live service behaves as its contract says. `recorded` lines are places where it was seen not to.
- What a model would answer. The simulator echoes; the contract says nothing of the content.
- Statuses the documents do not state. Content Safety, Language and Model Inference give none for a bad key or an
  unknown resource, so any 4xx passes there.
- Anything about a contract newer than the pinned commit. [contracts/azure/README.md](contracts/azure/README.md) says
  how to move it.
"""


def markdown(card: dict[str, Any]) -> str:
    contracts = list(card["contracts"].values())
    lines = [INTRODUCTION.format(headline=headline(card), **MANIFEST), *_headlines(card)]
    lines += [
        f"{card['totals']['without a gap']} of those implemented have no `gap`: they are conformant, or deviate only in the last three ways here.",
        "",
    ]
    lines += [
        *_kinds(card),
        "## Gaps to close, most worth mending first",
        "",
        *_gaps(card),
        "## Implemented operations",
        "",
    ]
    for contracted in contracts:
        lines += [
            f"### {contracted['title']} ({contracted['version']})",
            "",
            *_implemented(contracted),
            *_deviations(contracted),
        ]
    lines += ["## Operations that are not implemented", ""]
    for note in verdicts.refused_as_recorded():
        title = card["contracts"][note["contract"]]["title"]
        lines += [
            f"`{note['paths']}` in {title} is refused on purpose: the service was recorded refusing it (`{note['recording']}`).",
            "",
        ]
    for contracted in contracts:
        lines += _absent(contracted)
    lines += [
        METHOD,
        *(f"- [{page['name']}]({page['url']}) ({page['dated']}): {page['rules']}" for page in MANIFEST["pages"]),
        "",
    ]
    lines += [
        UNPROVEN,
        "Regenerate with `make conformance`. `tests/test_conformance.py` runs the same suite in the local gate.",
    ]
    return "\n".join(lines) + "\n"


def rendered(card: dict[str, Any]) -> dict[Path, str]:
    return {MARKDOWN: markdown(card), MACHINE: json.dumps(card, indent=2, ensure_ascii=False) + "\n"}


def write(card: dict[str, Any]) -> None:
    for path, text in rendered(card).items():
        path.write_text(text, encoding="utf-8")
