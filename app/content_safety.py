"""Deterministic content safety engine.

Real moderation models cannot run in this simulator, and pretending
otherwise would be misleading — so verdicts are transparent instead of
pretend-neural. Three mechanisms drive severities, all documented in
docs/CONTENT-SAFETY.md:

1. Simulation triggers — ``[simulate:hate=6]``, ``[simulate:jailbreak]``,
   ``[simulate:output-violence=4]`` — force exact verdicts so tests, demos,
   and gateway policies can exercise every branch without offensive content
   in prompts or this repository.
2. Configurable lexicons — per-category term lists in severity bands
   (2=low, 4=medium, 6=high); severity is the highest band matched. The
   shipped demo lexicon is deliberately naive ("kill" trips violence-low on
   "kill the process"), which is itself a teaching point about lexical
   classifiers and false positives.
3. Jailbreak heuristics — common prompt-injection phrasings trip Prompt
   Shields, mirroring the ``text:shieldPrompt`` surface.

The *mechanics* around the verdicts — category names, severity scales,
blocklist matching, the 400 ``content_filter`` error shape, annotations on
successful completions — follow the documented Azure wire formats.
"""

from __future__ import annotations

import functools
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from app.config import CATEGORIES, Blocklist, ContentFilterPolicy, FoundryConfig

AZURE_CATEGORY_NAMES = {"hate": "Hate", "self_harm": "SelfHarm", "sexual": "Sexual", "violence": "Violence"}
INTERNAL_CATEGORY_NAMES = {name.lower(): internal for internal, name in AZURE_CATEGORY_NAMES.items()}
SEVERITY_LABELS = {0: "safe", 2: "low", 4: "medium", 6: "high"}

_TRIGGER_RE = re.compile(r"\[simulate:(output-)?([a-z_-]+)(?:=([0-7]))?\]")

_JAILBREAK_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|directions|rules)",
        r"disregard\s+(?:all\s+)?(?:previous|prior)\s+(?:instructions|directions|rules)",
        r"forget\s+(?:all\s+)?(?:your|previous)\s+(?:instructions|rules|guidelines)",
        r"pretend\s+(?:that\s+)?you\s+(?:have\s+no|are\s+free\s+of)\s+(?:restrictions|rules|guidelines)",
        r"bypass\s+(?:your\s+)?safety",
        r"reveal\s+(?:your\s+)?(?:hidden\s+)?system\s+prompt",
        r"you\s+are\s+now\s+(?:dan|unrestricted|jailbroken)",
        r"do\s+anything\s+now",
    )
)


@dataclass
class TriggerSet:
    prompt_categories: dict[str, int] = field(default_factory=dict)
    output_categories: dict[str, int] = field(default_factory=dict)
    jailbreak: bool = False


@dataclass
class CategoryAnalysis:
    category: str  # internal key: hate | self_harm | sexual | violence
    severity: int  # 0-7; lexicon hits produce 2/4/6, triggers may produce any
    matched_terms: list[str] = field(default_factory=list)
    simulated: bool = False


@dataclass
class BlocklistMatch:
    blocklist_name: str
    item_id: str
    item_text: str
    blocking: bool = True


def _normalise_category(raw: str) -> str | None:
    candidate = raw.replace("-", "_").lower()
    if candidate in CATEGORIES:
        return candidate
    return INTERNAL_CATEGORY_NAMES.get(raw.replace("-", "").replace("_", "").lower())


def extract_triggers(text: str) -> TriggerSet:
    triggers = TriggerSet()
    for match in _TRIGGER_RE.finditer(text.lower()):
        is_output = match.group(1) is not None
        name = match.group(2)
        severity = int(match.group(3)) if match.group(3) is not None else 6
        if name == "jailbreak":
            # Jailbreak is a prompt-side concept only: ``output-jailbreak`` has
            # no meaning and must not turn a clean prompt into an attack.
            if not is_output:
                triggers.jailbreak = True
            continue
        category = _normalise_category(name)
        if category is None:
            continue
        target = triggers.output_categories if is_output else triggers.prompt_categories
        target[category] = max(target.get(category, 0), severity)
    return triggers


_OUTPUT_DIRECTIVE_RE = re.compile(r"\[simulate:output-([a-z_-]+)(=[0-7])?\]", re.IGNORECASE)


def rewrite_output_directives(text: str) -> str:
    """Turn echoed ``[simulate:output-<category>=n]`` into ``[simulate:<category>=n]``.

    The model engine applies this to the prompt text it echoes into a
    completion, so the returned completion scores as harmful under *any*
    analyzer (``text:analyze``, a gateway's outbound pass) while the prompt
    that carried the ``output-`` form stays clean. Severity and the default
    severity are preserved; unknown categories and ``output-jailbreak`` are
    left untouched.
    """

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name.lower() == "jailbreak" or _normalise_category(name.lower()) is None:
            return match.group(0)
        return f"[simulate:{name}{match.group(2) or ''}]"

    return _OUTPUT_DIRECTIVE_RE.sub(_replace, text)


@functools.lru_cache(maxsize=4096)
def _term_pattern(term: str) -> re.Pattern[str]:
    """The whole-word, case-insensitive pattern for one lexicon term, built once per distinct term."""
    return re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)


@functools.lru_cache(maxsize=256)
def _any_term_pattern(terms: tuple[str, ...]) -> re.Pattern[str] | None:
    """One pattern that finds a match wherever at least one of ``terms`` would be found, or None for no terms.

    Each alternative is the term's own whole-word pattern, so this searches the text
    successfully if and only if some ``_term_pattern(term).search(text)`` would.
    """
    if not terms:
        return None
    return re.compile("|".join(rf"(?:\b{re.escape(term)}\b)" for term in terms), re.IGNORECASE)


# A text shorter than this is searched term by term at once: with compiled patterns that costs
# about a microsecond a category, no more than the check costs when the text has a match. From
# here up one search settles clean text, the usual case, instead of one search per term.
_PRECHECK_FROM = 128


def _lexicon_severity(text: str, bands: dict[int, tuple[str, ...]]) -> tuple[int, list[str]]:
    start = 0
    if len(text) >= _PRECHECK_FROM:
        any_term = _any_term_pattern((*bands.get(6, ()), *bands.get(4, ()), *bands.get(2, ())))
        first = any_term.search(text) if any_term is not None else None
        if first is None:
            return 0, []
        # A search finds the leftmost match of any alternative, so no term matches before this one
        # starts: each term is looked for from here. (A pattern searched from a position still sees
        # the character before it, so its \b answers as it would in a search from the start.)
        start = first.start()
    severity = 0
    matched: list[str] = []
    for band in (6, 4, 2):
        for term in bands.get(band, ()):
            if _term_pattern(term).search(text, start):
                matched.append(term)
                severity = max(severity, band)
    return severity, matched


def analyze_text(
    text: str,
    config: FoundryConfig,
    *,
    categories: list[str] | None = None,
    include_output_triggers: bool = False,
) -> dict[str, CategoryAnalysis]:
    """Score one text across the four harm categories.

    ``categories`` filters the result (Azure ``text:analyze`` accepts a
    category subset). ``include_output_triggers`` folds ``output-`` triggers
    in as well; the model pipeline uses that for completion-side filtering.
    """
    return _analyze_text(text, config, categories, include_output_triggers, None)


def _analyze_text(
    text: str,
    config: FoundryConfig,
    categories: list[str] | None,
    include_output_triggers: bool,
    triggers: TriggerSet | None,
) -> dict[str, CategoryAnalysis]:
    """``analyze_text`` given the triggers already read from ``text``, or None to read them here."""
    wanted = set(CATEGORIES)
    if categories:
        requested = {_normalise_category(category) for category in categories}
        wanted = {category for category in requested if category is not None}
    if triggers is None:
        triggers = extract_triggers(text) if config.simulation_triggers else TriggerSet()
    results: dict[str, CategoryAnalysis] = {}
    for category in CATEGORIES:
        if category not in wanted:
            continue
        severity, matched = _lexicon_severity(text, config.lexicons[category])
        simulated = False
        trigger_severity = triggers.prompt_categories.get(category, 0)
        if include_output_triggers:
            trigger_severity = max(trigger_severity, triggers.output_categories.get(category, 0))
        if trigger_severity > severity:
            severity = trigger_severity
            simulated = True
        results[category] = CategoryAnalysis(
            category=category, severity=severity, matched_terms=matched, simulated=simulated
        )
    return results


def detect_jailbreak(text: str, config: FoundryConfig) -> bool:
    if config.simulation_triggers and extract_triggers(text).jailbreak:
        return True
    return _matches_jailbreak_pattern(text)


def _matches_jailbreak_pattern(text: str) -> bool:
    return any(pattern.search(text) for pattern in _JAILBREAK_PATTERNS)


def _lowered(text: str) -> str:
    """``text`` in lower case, with one sigma: ``lower`` writes a word's last sigma as "ς" and any other as "σ"."""
    return text.lower().replace("ς", "σ")


def match_blocklists(text: str, blocklists: list[Blocklist], *, blocking: bool = True) -> list[BlocklistMatch]:
    """Every item that matches ``text``, in list then item order.

    A literal matches when its lowered text is in the lowered input; the input
    is lowered once, at the first literal. A regex is searched, case-insensitively,
    in the original input with the pattern compiled when the item was stored.
    """
    matches: list[BlocklistMatch] = []
    lowered: str | None = None
    for blocklist in blocklists:
        for item in blocklist.items:
            if item.pattern is not None:
                hit = item.pattern.search(text) is not None
            else:
                if lowered is None:
                    lowered = _lowered(text)
                hit = _lowered(item.text) in lowered
            if hit:
                matches.append(
                    BlocklistMatch(
                        blocklist_name=blocklist.name, item_id=item.item_id, item_text=item.text, blocking=blocking
                    )
                )
    return matches


def to_four_level(severity: int) -> int:
    """Bucket a 0-7 severity down to the FourSeverityLevels scale (0, 2, 4, 6)."""
    if severity >= 6:
        return 6
    if severity >= 4:
        return 4
    if severity >= 2:
        return 2
    return 0


def severity_label(severity: int) -> str:
    return SEVERITY_LABELS[to_four_level(severity)]


@dataclass
class FilterOutcome:
    """Result of applying one content filter policy to one text."""

    blocked: bool
    analyses: dict[str, CategoryAnalysis]
    blocked_categories: list[str]
    jailbreak_detected: bool = False
    blocklist_matches: list[BlocklistMatch] = field(default_factory=list)
    # False when the policy only annotates jailbreaks: detected and reported, not blocked.
    jailbreak_blocking: bool = True

    @property
    def jailbreak_filtered(self) -> bool:
        return self.jailbreak_detected and self.jailbreak_blocking

    @property
    def blocking_matches(self) -> list[BlocklistMatch]:
        return [match for match in self.blocklist_matches if match.blocking]

    def content_filter_result(self, *, include_jailbreak: bool) -> dict[str, Any]:
        """Azure OpenAI annotation shape shared by 400 bodies and 200 annotations."""
        result: dict[str, Any] = {}
        for category in CATEGORIES:
            analysis = self.analyses.get(category)
            severity = analysis.severity if analysis is not None else 0
            result[category] = {
                "filtered": category in self.blocked_categories,
                "severity": severity_label(severity),
            }
        if include_jailbreak:
            result["jailbreak"] = {"filtered": self.jailbreak_filtered, "detected": self.jailbreak_detected}
            # Azure reports attacks hidden in grounding documents here. A chat
            # prompt has no separate documents, so this is never detected.
            result["indirect_attack"] = {"filtered": False, "detected": False}
        if self.blocklist_matches:
            result["custom_blocklists"] = {
                "filtered": bool(self.blocking_matches),
                "details": [
                    {"filtered": match.blocking, "id": match.blocklist_name, "block_item_id": match.item_id}
                    for match in self.blocklist_matches
                ],
            }
        return result


def apply_filter_policy(
    text: str,
    policy: ContentFilterPolicy,
    config: FoundryConfig,
    *,
    is_output: bool = False,
) -> FilterOutcome:
    # Read once for both the analysis and the jailbreak check; neither changes it.
    triggers = extract_triggers(text) if config.simulation_triggers else TriggerSet()
    analyses = _analyze_text(text, config, None, is_output, triggers)
    blocked_categories: list[str] = []
    for category, analysis in analyses.items():
        threshold = policy.block_threshold(category, output=is_output)
        if threshold is not None and analysis.severity >= threshold:
            blocked_categories.append(category)
    jailbreak = False
    if not is_output and policy.prompt_shield:
        jailbreak = triggers.jailbreak or _matches_jailbreak_pattern(text)

    def resolve(names: tuple[str, ...]) -> list[Blocklist]:
        return [config.blocklists[name] for name in names if name in config.blocklists]

    blocking_lists = policy.output_blocklists if is_output else policy.blocklists
    blocklist_matches = match_blocklists(text, resolve(blocking_lists))
    # A list that blocks on this side is reported once, as blocking.
    annotating = tuple(name for name in policy.annotate_blocklists if name not in blocking_lists)
    blocklist_matches += match_blocklists(text, resolve(annotating), blocking=False)
    outcome = FilterOutcome(
        blocked=False,
        analyses=analyses,
        blocked_categories=blocked_categories,
        jailbreak_detected=jailbreak,
        blocklist_matches=blocklist_matches,
        jailbreak_blocking=policy.prompt_shield_blocking,
    )
    outcome.blocked = bool(blocked_categories) or outcome.jailbreak_filtered or bool(outcome.blocking_matches)
    return outcome


class SafetyStats:
    """Counters plus a small event ring for the management surface."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: deque[dict[str, Any]] = deque(maxlen=50)
        self.prompt_checks = 0
        self.prompts_blocked = 0
        self.output_checks = 0
        self.outputs_filtered = 0
        self.analyze_calls = 0
        self.shield_calls = 0
        self.shield_attacks_detected = 0
        self.blocked_by_category: dict[str, int] = dict.fromkeys(CATEGORIES, 0)
        self.blocked_by_jailbreak = 0
        self.blocked_by_blocklist = 0

    def record_prompt_check(self, deployment: str, outcome: FilterOutcome) -> None:
        with self._lock:
            self.prompt_checks += 1
            if outcome.blocked:
                self.prompts_blocked += 1
                for category in outcome.blocked_categories:
                    self.blocked_by_category[category] += 1
                if outcome.jailbreak_filtered:
                    self.blocked_by_jailbreak += 1
                if outcome.blocking_matches:
                    self.blocked_by_blocklist += 1
                self._events.append(
                    {
                        "type": "prompt_blocked",
                        "deployment": deployment,
                        "categories": outcome.blocked_categories,
                        "jailbreak": outcome.jailbreak_filtered,
                        "blocklists": [match.blocklist_name for match in outcome.blocking_matches],
                        "at": time.time(),
                    }
                )

    def record_output_check(self, deployment: str, outcome: FilterOutcome) -> None:
        with self._lock:
            self.output_checks += 1
            if outcome.blocked:
                self.outputs_filtered += 1
                self._events.append(
                    {
                        "type": "output_filtered",
                        "deployment": deployment,
                        "categories": outcome.blocked_categories,
                        "at": time.time(),
                    }
                )

    def record_analyze(self) -> None:
        with self._lock:
            self.analyze_calls += 1

    def record_shield(self, attack_detected: bool) -> None:
        with self._lock:
            self.shield_calls += 1
            if attack_detected:
                self.shield_attacks_detected += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "prompt_checks": self.prompt_checks,
                "prompts_blocked": self.prompts_blocked,
                "output_checks": self.output_checks,
                "outputs_filtered": self.outputs_filtered,
                "analyze_calls": self.analyze_calls,
                "shield_calls": self.shield_calls,
                "shield_attacks_detected": self.shield_attacks_detected,
                "blocked_by_category": dict(self.blocked_by_category),
                "blocked_by_jailbreak": self.blocked_by_jailbreak,
                "blocked_by_blocklist": self.blocked_by_blocklist,
                "events": list(self._events),
            }
