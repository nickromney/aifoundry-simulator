"""Deterministic PII detection for the Azure AI Language surface.

The real service runs NER models; this simulator cannot, so detection is
transparent instead of pretend-neural (documented in docs/PII.md):

1. Regex detectors with validators for structured identifiers — Email,
   PhoneNumber, CreditCardNumber (Luhn-checked), USSocialSecurityNumber,
   UKNationalInsuranceNumber and IPAddress (IPv4, octets 0-255).
2. Simulation triggers for entities a regex cannot find, following the
   ``[simulate:...]`` convention: ``[simulate:pii=Person:Jane Doe]`` makes
   every occurrence of ``Jane Doe`` in the document a ``Person`` entity.
   Any supported category may be forced the same way.

Entities carry Python string indices (Unicode code points) internally, and
``redact`` works on those. The wire offsets and lengths are converted from
them at the edge (``entity_payloads``) to the requested ``stringIndexType``:
``UnicodeCodePoint`` as is, ``Utf16CodeUnit`` and ``TextElements_v8``
converted. The last is Azure's default and counts what a reader sees as one
character; ``text_elements`` says which rules are kept (docs/PII.md).

Redaction follows the documented policy kinds: ``characterMask`` keeps the
text the same length and only replaces entity characters (so a JSON body
stays valid JSON), ``entityMask`` substitutes ``[CATEGORY-N]`` and
``noMask`` returns the text as it was.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import accumulate

MODEL_VERSION = "2026-05-01"

# Canonical category names, in the order overlapping matches are preferred
# when two detectors claim the same span with the same length.
CATEGORIES: tuple[str, ...] = (
    "Person",
    "Email",
    "USSocialSecurityNumber",
    "UKNationalInsuranceNumber",
    "CreditCardNumber",
    "IPAddress",
    "PhoneNumber",
)
_CANONICAL = {name.lower(): name for name in CATEGORIES}
_PRIORITY = {name: index for index, name in enumerate(CATEGORIES)}

CONFIDENCE = {
    "Person": 1.0,  # only produced by an explicit simulation trigger
    "Email": 0.8,
    "USSocialSecurityNumber": 0.85,
    "UKNationalInsuranceNumber": 0.85,
    "CreditCardNumber": 0.9,
    "IPAddress": 0.8,
    "PhoneNumber": 0.8,
}

# The ``stringIndexType`` values the live service took on 15 December 2026. It refused the singular ``TextElement_v8``.
STRING_INDEX_TYPES = ("TextElements_v8", "UnicodeCodePoint", "Utf16CodeUnit")
DEFAULT_STRING_INDEX_TYPE = "TextElements_v8"

# Characters Azure documents as valid ``redactionCharacter`` values.
REDACTION_CHARACTERS = frozenset("!#$%&*+-=?@^_~")
POLICY_KINDS = ("characterMask", "entityMask", "noMask", "syntheticReplacement")

# ``syntheticReplacement`` stand-ins. Azure picks at random from a set it does
# not publish; here the entity's text picks one, so the same value is always
# replaced by the same stand-in. Every value is a reserved or documentation one.
SYNTHETIC_VALUES: dict[str, tuple[str, ...]] = {
    "Person": ("Sam Johnson", "Alex Morgan", "Jordan Lee"),
    "Email": ("sam.johnson@example.com", "alex.morgan@example.org", "jordan.lee@example.net"),
    "USSocialSecurityNumber": ("078-05-1120", "219-09-9999"),
    "UKNationalInsuranceNumber": ("QQ 12 34 56 C", "QQ 65 43 21 A"),
    "CreditCardNumber": ("4111 1111 1111 1111", "5555 5555 5555 4444"),
    "IPAddress": ("192.0.2.10", "198.51.100.20", "203.0.113.30"),
    "PhoneNumber": ("202-555-0101", "202-555-0145", "202-555-0188"),
}


def synthetic_value(category: str, text: str) -> str:
    choices = SYNTHETIC_VALUES[category]
    return choices[sum(text.encode("utf-8")) % len(choices)]


def canonical_category(raw: str) -> str | None:
    return _CANONICAL.get(raw.lower())


def _luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _credit_card_valid(match: str) -> bool:
    digits = re.sub(r"[ -]", "", match)
    return 13 <= len(digits) <= 19 and _luhn_valid(digits)


def _ipv4_valid(match: str) -> bool:
    return all(int(octet) <= 255 for octet in match.split("."))


@dataclass(frozen=True)
class _Detector:
    category: str
    pattern: re.Pattern[str]
    validate: Callable[[str], bool] | None = None


_DETECTORS: tuple[_Detector, ...] = (
    _Detector("Email", re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")),
    _Detector(
        "USSocialSecurityNumber",
        re.compile(r"(?<![\w-])(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?![\w-])"),
    ),
    _Detector(
        "UKNationalInsuranceNumber",
        re.compile(
            r"(?<![\w])(?!BG|GB|KN|NK|NT|TN|ZZ)[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z] ?\d{2} ?\d{2} ?\d{2} ?[A-D](?![\w])"
        ),
    ),
    _Detector("CreditCardNumber", re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])"), _credit_card_valid),
    _Detector("IPAddress", re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])"), _ipv4_valid),
    _Detector(
        "PhoneNumber",
        re.compile(
            r"(?<![\w+])(?:"
            r"\+1[ .-]?\(?\d{3}\)?[ .-]?\d{3}[ .-]\d{4}"  # +1 (555) 010-0199
            r"|\(\d{3}\) ?\d{3}[ .-]\d{4}"  # (555) 010-0199
            r"|\d{3}[.-]\d{3}[.-]\d{4}"  # 555-010-0199
            r"|\+44 ?\d{2,4} ?\d{3,4} ?\d{3,4}"  # +44 20 7946 0958
            r"|0\d{3,4} \d{3} ?\d{3,4}"  # 020 7946 0958 / 01632 960 001
            r"|(?<![.-])\d{3}-\d{4}(?!-)"  # 555-0100, which live reports too
            r")(?![\w])"
        ),
    ),
)

# ``[simulate:pii=Person:Jane Doe]``. The value cannot contain ``"`` or
# ``\`` so a characterMask redaction never breaks a surrounding JSON string.
_TRIGGER_RE = re.compile(r"\[simulate:pii=([A-Za-z]+):([^\]\"\\]+)\]")


@dataclass(frozen=True)
class PiiEntity:
    text: str
    category: str
    offset: int
    length: int
    confidence_score: float

    def payload(self) -> dict[str, object]:
        return {
            "text": self.text,
            "category": self.category,
            "offset": self.offset,
            "length": self.length,
            "confidenceScore": self.confidence_score,
        }


def _regional(char: str) -> bool:
    """One half of a flag."""
    return "\U0001f1e6" <= char <= "\U0001f1ff"


# Where an element may be joined: a CR LF, or a run of characters outside ASCII.
_MAY_JOIN_RE = re.compile(r"\r\n|[^\x00-\x7f]+")
# UTF-16 code units by plane, the plane being read from UTF-32. A lone surrogate is in plane 0, and takes one.
_UTF16_UNITS = bytes([1] + [2] * 255)


def text_elements(text: str) -> list[int]:
    """How many text elements end by each position: ``found[i]`` counts those in ``text[:i]``.

    The Unicode rules kept are the common ones: marks, variation selectors
    and skin tones join the character before them, a zero-width joiner joins
    its neighbours, two regional indicators make a flag, and CR LF is one.
    Korean jamo and the Indic conjunct rules are left out.
    """
    # No ASCII character is a mark, a joiner, a skin tone, a regional indicator or a symbol, so one joins
    # the character before it only as the LF of a CR LF, and leaves no flag half made for the next. Runs
    # of ASCII are counted in bulk; the rules are applied only to the runs of other characters.
    found, count, done = [0], 0, 0
    for match in _MAY_JOIN_RE.finditer(text):
        start, end = match.span()
        found.extend(range(count + 1, count + 1 + start - done))
        count += start - done
        if text[start] == "\r":
            found += (count + 1, count + 1)
            count += 1
        else:
            flags, previous = 0, text[start - 1] if start else ""
            for char in text[start:end]:
                category, regional = unicodedata.category(char), _regional(char)
                joined = previous != "" and (
                    char == "\u200d"
                    or category in ("Mn", "Me", "Mc")
                    or "\U0001f3fb" <= char <= "\U0001f3ff"
                    or (previous == "\u200d" and category == "So")
                    or (regional and flags % 2 == 1)
                )
                flags = flags + 1 if regional else 0
                count += not joined
                found.append(count)
                previous = char
        done = end
    found.extend(range(count + 1, count + 1 + len(text) - done))
    return found


def _positions(text: str, string_index_type: str) -> Sequence[int]:
    """``found[i]`` is the length of ``text[:i]`` in the requested unit."""
    if string_index_type == "UnicodeCodePoint":
        return range(len(text) + 1)
    if string_index_type == "Utf16CodeUnit":
        # In UTF-32 the third byte of a character is its plane: 0 for one UTF-16 unit, 1 to 16 for two.
        return list(accumulate(text.encode("utf-32-le", "surrogatepass")[2::4].translate(_UTF16_UNITS), initial=0))
    return text_elements(text)


def entity_payloads(
    text: str,
    entities: list[PiiEntity],
    string_index_type: str,
    *,
    typed: bool = True,
    redaction: Redaction | None = None,
) -> list[dict[str, object]]:
    """Wire entities with offsets and lengths in ``string_index_type`` units; ``entities`` hold code points.

    ``typed`` adds ``type`` and ``tags``, which api-versions before 2025-11-01
    leave out; ``redaction`` adds what replaced each entity and where it is in
    the redacted text, which 2025-11-01 leaves out too.
    """
    if not entities:
        return []
    at = _positions(text, string_index_type)
    # Live counted the mask's place in UTF-16 units whatever the request asked for.
    masked = _positions(redaction.text, "Utf16CodeUnit") if redaction is not None else ()
    payloads: list[dict[str, object]] = []
    for index, entity in enumerate(entities):
        payload = entity.payload()
        payload["offset"] = at[entity.offset]
        payload["length"] = at[entity.offset + entity.length] - at[entity.offset]
        if typed:
            payload["type"] = entity.category
            payload["tags"] = [{"name": entity.category, "confidenceScore": entity.confidence_score}]
        if redaction is not None:
            start, mask = redaction.masks[index]
            payload["mask"] = mask
            payload["maskOffset"] = masked[start]
            payload["maskLength"] = masked[start + len(mask)] - masked[start]
        payloads.append(payload)
    return payloads


def _trigger_candidates(text: str) -> list[PiiEntity]:
    candidates: list[PiiEntity] = []
    for trigger in _TRIGGER_RE.finditer(text):
        category = canonical_category(trigger.group(1))
        value = trigger.group(2).strip()
        if category is None or not value:
            continue
        for occurrence in re.finditer(re.escape(value), text):
            candidates.append(PiiEntity(value, category, occurrence.start(), len(value), CONFIDENCE["Person"]))
    return candidates


def detect(text: str, categories: set[str] | None = None, *, simulation_triggers: bool = True) -> list[PiiEntity]:
    """Return non-overlapping entities in offset order.

    ``categories`` limits the result to canonical category names (Azure's
    ``piiCategories``); ``None`` means every supported category. Where spans
    overlap, the earliest wins, then the longest, then the category order in
    ``CATEGORIES``.
    """
    candidates: list[PiiEntity] = _trigger_candidates(text) if simulation_triggers else []
    for detector in _DETECTORS:
        for match in detector.pattern.finditer(text):
            value = match.group(0)
            if detector.validate is not None and not detector.validate(value):
                continue
            candidates.append(
                PiiEntity(value, detector.category, match.start(), len(value), CONFIDENCE[detector.category])
            )
    if categories is not None:
        candidates = [entity for entity in candidates if entity.category in categories]
    candidates.sort(key=lambda entity: (entity.offset, -entity.length, _PRIORITY[entity.category]))
    selected: list[PiiEntity] = []
    end = -1
    for entity in candidates:
        if entity.offset >= end:
            selected.append(entity)
            end = entity.offset + entity.length
    return selected


@dataclass(frozen=True)
class RedactionPolicy:
    kind: str = "characterMask"
    character: str = "*"
    entity_types: frozenset[str] | None = None
    is_default: bool = False


def _policy_for(category: str, policies: list[RedactionPolicy]) -> RedactionPolicy:
    """The first policy that names the category, else the default one."""
    named = (policy for policy in policies if policy.entity_types is not None and category in policy.entity_types)
    default = (policy for policy in policies if policy.is_default)
    return next(named, None) or next(default, None) or RedactionPolicy()


@dataclass(frozen=True)
class Redaction:
    """The redacted text, and for each entity where its replacement starts in it and what that is."""

    text: str
    masks: list[tuple[int, str]]


def redact(text: str, entities: list[PiiEntity], policies: list[RedactionPolicy]) -> Redaction:
    parts: list[str] = []
    masks: list[tuple[int, str]] = []
    cursor = written = 0
    labels: dict[tuple[str, str], str] = {}
    for entity in entities:
        policy = _policy_for(entity.category, policies)
        kept = text[cursor : entity.offset]
        if policy.kind == "characterMask":
            mask = policy.character * entity.length
        elif policy.kind == "entityMask":
            # One count across every category, as live numbered an email 1 and the phone number after it 2.
            mask = labels.setdefault((entity.category, entity.text), f"[{entity.category.upper()}-{len(labels) + 1}]")
        elif policy.kind == "syntheticReplacement":
            mask = synthetic_value(entity.category, entity.text)
        else:  # noMask
            mask = entity.text
        parts += [kept, mask]
        masks.append((written + len(kept), mask))
        written += len(kept) + len(mask)
        cursor = entity.offset + entity.length
    parts.append(text[cursor:])
    return Redaction("".join(parts), masks)
