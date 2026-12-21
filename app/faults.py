"""Operator-injected faults and latency for the inference surfaces.

A rule set is one runtime resource: ``PUT /foundry/management/faults``
replaces it, ``GET`` reads it with per-rule fire counts, ``DELETE`` clears it.
Rules are process-local, are never part of the config file, and are cleared
by ``POST /foundry/management/reset``.

Each inference request (chat, embeddings, Responses, on all three route
families) asks ``FaultRules.decide`` once, after authentication and deployment
resolution. Rules are tried in order; one fires when its selector matches, its
``times`` budget is not spent and its ``probability`` roll passes. A firing
rule adds its ``latency_ms``. A latency-only rule lets the walk continue; the
first firing rule with a ``fault`` ends it, so delays add up and faults never
stack. The sibling apim-simulator's backend fault rules walk the same way.

The roll comes from one ``random.Random`` seeded by the rule set's ``seed``,
so a fixed seed and a fixed request order give the same faults every run.
"""

from __future__ import annotations

import random
import threading
from dataclasses import dataclass
from typing import Any

# Fault type -> (HTTP status, Azure-style error code, message).
FAULT_TYPES: dict[str, tuple[int, str, str]] = {
    "rate_limit": (
        429,
        "429",
        "Requests to this deployment have exceeded the rate limit of the simulated pricing tier. "
        "Please retry after {retry_after} seconds. (Injected by the simulator's fault rules.)",
    ),
    "server_error": (
        500,
        "InternalServerError",
        "The server had an error while processing the request. (Injected by the simulator's fault rules.)",
    ),
    "service_unavailable": (
        503,
        "ServiceUnavailable",
        "The service is temporarily unable to process the request. (Injected by the simulator's fault rules.)",
    ),
}
DEFAULT_RETRY_AFTER_SECONDS = 1
MAX_RULES = 64
MAX_LATENCY_MS = 600_000

_RULE_FIELDS = frozenset({"name", "deployment", "probability", "times", "latency_ms", "fault"})
_FAULT_FIELDS = frozenset({"type", "retry_after_seconds"})
_SET_FIELDS = frozenset({"seed", "rules"})


class FaultError(ValueError):
    """A fault rule set the simulator refuses."""


@dataclass(frozen=True)
class Fault:
    type: str
    retry_after_seconds: int | None = None

    @property
    def status(self) -> int:
        return FAULT_TYPES[self.type][0]

    @property
    def code(self) -> str:
        return FAULT_TYPES[self.type][1]

    @property
    def message(self) -> str:
        return FAULT_TYPES[self.type][2].format(retry_after=self.retry_after_seconds)

    def as_json(self) -> dict[str, Any]:
        document: dict[str, Any] = {"type": self.type}
        if self.retry_after_seconds is not None:
            document["retry_after_seconds"] = self.retry_after_seconds
        return document


@dataclass(frozen=True)
class FaultRule:
    name: str
    deployment: str | None = None
    probability: float = 1.0
    times: int | None = None
    latency_ms: int = 0
    fault: Fault | None = None

    def as_json(self, fired: int) -> dict[str, Any]:
        return {
            "name": self.name,
            "deployment": self.deployment,
            "probability": self.probability,
            "times": self.times,
            "latency_ms": self.latency_ms,
            "fault": None if self.fault is None else self.fault.as_json(),
            "fired": fired,
        }


@dataclass(frozen=True)
class Decision:
    """What one request suffers: the rules that fired, their summed delay and at most one fault."""

    rules: tuple[str, ...] = ()
    latency_ms: int = 0
    fault: Fault | None = None


NO_FAULT = Decision()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise FaultError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_fields(raw: dict[str, Any], allowed: frozenset[str], context: str) -> None:
    unknown = sorted(set(raw) - allowed)
    _require(not unknown, f"{context}: unknown field(s) {', '.join(unknown)}")


def _parse_fault(raw: Any, context: str) -> Fault | None:
    if raw is None:
        return None
    _require(isinstance(raw, dict), f"{context}.fault must be an object or null")
    _check_fields(raw, _FAULT_FIELDS, f"{context}.fault")
    fault_type = raw.get("type")
    _require(
        isinstance(fault_type, str) and fault_type in FAULT_TYPES,
        f"{context}.fault.type must be one of {', '.join(sorted(FAULT_TYPES))}",
    )
    retry_after = raw.get("retry_after_seconds")
    if fault_type == "rate_limit":
        if retry_after is None:
            retry_after = DEFAULT_RETRY_AFTER_SECONDS
        _require(
            _is_int(retry_after) and retry_after >= 0,
            f"{context}.fault.retry_after_seconds must be a non-negative integer",
        )
    else:
        _require(retry_after is None, f"{context}.fault.retry_after_seconds applies only to rate_limit")
    return Fault(type=fault_type, retry_after_seconds=retry_after)


def _parse_rule(raw: Any, index: int) -> FaultRule:
    context = f"rules[{index}]"
    _require(isinstance(raw, dict), f"{context} must be an object")
    _check_fields(raw, _RULE_FIELDS, context)
    name = raw.get("name")
    _require(isinstance(name, str) and bool(name.strip()), f"{context}.name is required")
    deployment = raw.get("deployment")
    _require(
        deployment is None or (isinstance(deployment, str) and bool(deployment)),
        f"{context}.deployment must be a deployment name or null",
    )
    probability = raw.get("probability", 1)
    _require(
        isinstance(probability, int | float) and not isinstance(probability, bool) and 0 <= probability <= 1,
        f"{context}.probability must be a number between 0 and 1",
    )
    times = raw.get("times")
    _require(times is None or (_is_int(times) and times >= 1), f"{context}.times must be a positive integer or null")
    latency_ms = raw.get("latency_ms", 0)
    _require(
        _is_int(latency_ms) and 0 <= latency_ms <= MAX_LATENCY_MS,
        f"{context}.latency_ms must be an integer between 0 and {MAX_LATENCY_MS}",
    )
    fault = _parse_fault(raw.get("fault"), context)
    _require(latency_ms > 0 or fault is not None, f"{context} needs latency_ms, fault, or both")
    return FaultRule(
        name=name,
        deployment=deployment,
        probability=float(probability),
        times=times,
        latency_ms=latency_ms,
        fault=fault,
    )


def parse_rule_set(raw: Any) -> tuple[int | None, tuple[FaultRule, ...]]:
    """Validate a PUT body: ``{"seed": int | null, "rules": [...]}``."""
    _require(isinstance(raw, dict), "the body must be an object with 'rules'")
    _check_fields(raw, _SET_FIELDS, "body")
    seed = raw.get("seed")
    _require(seed is None or _is_int(seed), "seed must be an integer or null")
    raw_rules = raw.get("rules")
    _require(isinstance(raw_rules, list), "rules must be an array")
    _require(len(raw_rules) <= MAX_RULES, f"at most {MAX_RULES} rules are allowed")
    rules = tuple(_parse_rule(entry, index) for index, entry in enumerate(raw_rules))
    names = [rule.name for rule in rules]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    _require(not duplicates, f"rule names must be unique; repeated: {', '.join(duplicates)}")
    return seed, rules


class FaultRules:
    """Thread-safe process-local fault rule set with per-rule fire counts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seed: int | None = None
        self._rules: tuple[FaultRule, ...] = ()
        self._fired: dict[str, int] = {}
        self._random = random.Random()  # noqa: S311 - simulation, not security

    def replace(self, seed: int | None, rules: tuple[FaultRule, ...]) -> None:
        with self._lock:
            self._seed = seed
            self._rules = rules
            self._fired = {rule.name: 0 for rule in rules}
            self._random = random.Random(seed)  # noqa: S311 - simulation, not security

    def clear(self) -> int:
        """Remove every rule and return how many there were."""
        with self._lock:
            removed = len(self._rules)
            self._seed = None
            self._rules = ()
            self._fired = {}
            return removed

    def naming(self, deployment: str) -> list[str]:
        """The names of the rules that select ``deployment``, in rule order."""
        with self._lock:
            return [rule.name for rule in self._rules if rule.deployment == deployment]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "seed": self._seed,
                "rules": [rule.as_json(self._fired[rule.name]) for rule in self._rules],
            }

    def decide(self, deployment: str) -> Decision:
        """Walk the rules for a request to ``deployment``, counting each one that fires."""
        if not self._rules:  # the normal case: no lock, no roll
            return NO_FAULT
        with self._lock:
            fired: list[str] = []
            latency_ms = 0
            fault: Fault | None = None
            for rule in self._rules:
                if rule.deployment is not None and rule.deployment != deployment:
                    continue
                if rule.times is not None and self._fired[rule.name] >= rule.times:
                    continue
                if rule.probability < 1 and self._random.random() >= rule.probability:
                    continue
                self._fired[rule.name] += 1
                fired.append(rule.name)
                latency_ms += rule.latency_ms
                if rule.fault is not None:
                    fault = rule.fault
                    break
        if not fired:
            return NO_FAULT
        return Decision(rules=tuple(fired), latency_ms=latency_ms, fault=fault)
