"""Why each deviation is there: the service was recorded making it, or contracts/azure/deviations.yml explains it."""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace

import yaml

from scripts.conformance.contract import AZURE, contract
from scripts.conformance.recordings import recorded
from scripts.conformance.suite import Area

REGISTER = AZURE / "deviations.yml"
# In the order the scorecard lists them.
KINDS = ("gap", "limit", "doubt", "recorded")


@dataclass(frozen=True)
class Entry:
    """One explanation, and the findings it covers."""

    id: str
    kind: str
    why: str
    findings: tuple[str, ...]
    contracts: tuple[str, ...]
    operations: tuple[str, ...] = ()
    priority: int = 0
    source: str = ""

    def covers(self, name: str, key: str, finding: str) -> bool:
        """A finding is named in full, by its start and a ``*``, or with ``'*'`` for any one quoted value."""
        if name not in self.contracts or (self.operations and key not in self.operations):
            return False
        return any(_names(line, finding) for line in self.findings)


def _names(line: str, finding: str) -> bool:
    if "'*'" in line:
        return re.fullmatch("'[^']*'".join(map(re.escape, line.split("'*'"))), finding) is not None
    return finding == line or (line.endswith("*") and finding.startswith(line[:-1]))


@dataclass(frozen=True)
class Verdict:
    """One deviation of one operation, and what accounts for it."""

    contract: str
    operation: str
    finding: str
    kind: str
    why: str
    entry: str = ""


@dataclass
class Result:
    """Everything the suite found on one implemented operation."""

    contract: str
    operation: str
    checks: int = 0
    areas: list[Area] = field(default_factory=list)

    @property
    def findings(self) -> list[str]:
        return sorted({finding for area in self.areas for finding in area.findings})


@functools.cache
def register() -> tuple[Entry, ...]:
    raw = yaml.safe_load(REGISTER.read_text(encoding="utf-8"))["deviations"]
    return tuple(
        Entry(
            id=entry["id"],
            kind=entry["kind"],
            why=entry["why"],
            findings=tuple(entry["findings"]),
            contracts=tuple(entry["contracts"]),
            operations=tuple(entry.get("operations", ())),
            priority=entry.get("priority", 0),
            source=entry.get("source", ""),
        )
        for entry in raw
    )


def refused_as_recorded() -> list[dict[str, str]]:
    return yaml.safe_load(REGISTER.read_text(encoding="utf-8"))["refused_as_recorded"]


def _noun(key: str) -> str:
    """What an operation deals in, so that the chat of one surface can be set beside the chat of another."""
    return next((noun for noun in ("chat/completions", "embeddings", "responses", "models") if noun in key), key)


def _nearby(name: str, key: str, finding: str) -> tuple[str, str] | None:
    """The same deviation recorded beside this operation: in another contract's operation on the same thing, or,
    for a refusal, whose shape a contract's operations share, anywhere in this contract."""
    elsewhere = [(other, seen[finding]) for other, seen in recorded().items() if finding in seen]
    shared = finding.startswith("refusal")
    same_contract = [(f"`{other[1]}`", where) for other, where in elsewhere if other[0] == name and shared]
    same_noun = [(f"`{o[1]}` of {o[0]}", where) for o, where in elsewhere if _noun(o[1]) == _noun(key)]
    return next(iter([*same_contract, *same_noun]), None)


def verdict(name: str, key: str, finding: str) -> Verdict | None:
    """What accounts for a finding, or None when nothing does and it is news.

    A recording of this very operation settles it. The register comes next:
    where it calls something the simulator's own gap, a recording of another
    operation does not excuse it.
    """
    here = recorded().get((name, key), {}).get(finding)
    if here:
        return Verdict(name, key, finding, "recorded", f"the service was recorded doing the same (`{here}`)")
    for entry in register():
        if entry.covers(name, key, finding):
            return Verdict(name, key, finding, entry.kind, entry.why, entry.id)
    near = _nearby(name, key, finding)
    if near:
        why = f"the service was recorded doing the same on {near[0]} (`{near[1]}`)"
        return Verdict(name, key, finding, "recorded", why)
    return None


def unexplained(name: str, key: str, findings: Iterable[str]) -> list[str]:
    return [finding for finding in sorted(findings) if verdict(name, key, finding) is None]


def stale(results: Iterable[Result]) -> list[str]:
    """Lines of the register that no longer describe anything, so that a mended deviation leaves it."""
    seen = [(result.contract, result.operation, finding) for result in results for finding in result.findings]
    lines = []
    for entry in register():
        for line in entry.findings:
            alone = replace(entry, findings=(line,))
            covered = [s for s in seen if alone.covers(*s) and s[2] not in recorded().get((s[0], s[1]), {})]
            lines += [] if covered else [f"{entry.id}: {line}"]
        lines += [f"{entry.id}: no operation {key}" for key in entry.operations if not _known(entry, key)]
    return lines


def _known(entry: Entry, key: str) -> bool:
    return any(key in contract(name).operations for name in entry.contracts)
