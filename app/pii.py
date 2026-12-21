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
``noMask`` returns the text as it was. For the same reason no entity is
found in a JSON escape such as ``\\n`` (``_without_escapes``).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import accumulate
from operator import sub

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


_ANY_DIGIT = re.compile(r"\d")


def _has_digit(text: str) -> bool:
    """Whether ``\\d`` matches anywhere in ``text``: any decimal digit, not only 0 to 9."""
    if text.isascii():
        return any(map(text.__contains__, "0123456789"))
    return _ANY_DIGIT.search(text) is not None


def _has_at(text: str) -> bool:
    return "@" in text


@dataclass(frozen=True)
class _Detector:
    """``needs`` is a quick test a text must pass for ``pattern`` to match anywhere in it.

    Every pattern but Email's has a digit on every path through it, and Email's
    has an "@"; tests/test_language_pii.py reads that out of each pattern. A text
    that fails the test is not scanned.
    """

    category: str
    pattern: re.Pattern[str]
    validate: Callable[[str], bool] | None = None
    needs: Callable[[str], bool] = _has_digit


_DETECTORS: tuple[_Detector, ...] = (
    _Detector(
        "Email",
        re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"),
        needs=_has_at,
    ),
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
# A JSON escape, read left to right so that ``\\`` is one and an ``n`` after it is text.
_ESCAPE_RE = re.compile(r'\\(?:u[0-9A-Fa-f]{4}|["\\/bfnrt])')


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


# UTF-16 code units by plane, the plane being read from UTF-32. A lone surrogate is in plane 0, and takes one.
_UTF16_UNITS = bytes([1] + [2] * 255)
# Code points ``_Kinds`` remembers before it forgets them all: a document of 5,120 elements fits, in about 0.5 MB.
_KINDS_HELD = 8192


class _Kinds(dict[int, str]):
    """A character's part in the rules, by code point, worked out when first asked for (see ``text_elements``)."""

    def __missing__(self, code: int) -> str:
        category = unicodedata.category(chr(code))
        if code == 0x200D:
            kind = "z"
        elif category in ("Mn", "Me", "Mc") or 0x1F3FB <= code <= 0x1F3FF:
            kind = "j"
        elif 0x1F1E6 <= code <= 0x1F1FF:
            kind = "r"
        else:
            kind = "s" if category == "So" else "c" if code == 0x0D else "n" if code == 0x0A else "o"
        if len(self) >= _KINDS_HELD:
            self.clear()
        self[code] = kind
        return kind


_KINDS = _Kinds()
# A step of 0 for a character joined to the one before it (kind j, z or upper case), 1 for any other.
_STEPS = bytes(0 if chr(byte) in "jzRSN" else 1 for byte in range(256))


def text_elements(text: str) -> list[int]:
    """How many text elements end by each position: ``found[i]`` counts those in ``text[:i]``.

    The Unicode rules kept are the common ones: marks, variation selectors
    and skin tones join the character before them, a zero-width joiner joins
    its neighbours, two regional indicators make a flag, and CR LF is one.
    Korean jamo and the Indic conjunct rules are left out.
    """
    # Each character becomes a letter for its kind: j a mark or skin tone, z the joiner, r a regional
    # indicator, s another symbol (So), c CR, n LF, o anything else. j and z always join; the rest join
    # only after a certain character, which the replacements upper-case. Left to right without overlap,
    # "rr" makes every second regional in a row the end of a flag; a regional or symbol after a joiner
    # joins it; an LF after a CR joins it. No replacement makes a pair another looks for, but a regional
    # after a joiner still pairs, so "rr" goes first. The first character never joins.
    kinds = text.translate(_KINDS).replace("rr", "rR").replace("zr", "zR").replace("zs", "zS").replace("cn", "cN")
    steps = bytearray(kinds.encode().translate(_STEPS))
    if steps:
        steps[0] = 1
    return list(accumulate(steps, initial=0))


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


def _without_escapes(text: str) -> str:
    """``text`` with each JSON escape blanked, at the same length, so that no entity is found in one.

    The ``n`` of ``\\n`` is not the first letter of the word after it, and
    masking it would leave a string that is no longer JSON.
    """
    if "\\" not in text:
        return text
    return _ESCAPE_RE.sub(lambda escape: "\0" * len(escape.group()), text)


def _trigger_candidates(text: str, scanned: str) -> list[PiiEntity]:
    """Each trigger's value wherever it stands as whole text elements, once for each category that names it.

    Half a character is not an entity: a combining mark alone was found
    inside every "é", with a length of no text elements, and a document may
    hold any number of marks inside its 5,120 elements.
    """
    candidates: list[PiiEntity] = []
    asked: set[tuple[str, str]] = set()
    starts: bytes | None = None
    for trigger in _TRIGGER_RE.finditer(text):
        category = canonical_category(trigger.group(1))
        value = trigger.group(2).strip()
        if category is None or not value or (category, value) in asked:
            continue
        asked.add((category, value))
        if starts is None:
            # 1 where a text element starts, and after the last one.
            elements = text_elements(text)
            starts = bytes(map(sub, elements[1:], elements)) + b"\1"
        if _KINDS[ord(value[0])] in "jz":
            # It opens with a mark or a joiner, which starts a text element only as the first character of all.
            found_at = iter([0] if scanned.startswith(value) else [])
        else:
            found_at = (occurrence.start() for occurrence in re.finditer(re.escape(value), scanned))
        for offset in found_at:
            if starts[offset] and starts[offset + len(value)]:
                candidates.append(PiiEntity(value, category, offset, len(value), CONFIDENCE["Person"]))
    return candidates


def detect(text: str, categories: set[str] | None = None, *, simulation_triggers: bool = True) -> list[PiiEntity]:
    """Return non-overlapping entities in offset order.

    ``categories`` limits the result to canonical category names (Azure's
    ``piiCategories``); ``None`` means every supported category. Where spans
    overlap, the earliest wins, then the longest, then the category order in
    ``CATEGORIES``.
    """
    scanned = _without_escapes(text)
    candidates: list[PiiEntity] = _trigger_candidates(text, scanned) if simulation_triggers else []
    passed: dict[Callable[[str], bool], bool] = {}
    for detector in _DETECTORS:
        if categories is not None and detector.category not in categories:
            # Its entities would be dropped below, before any overlap is settled.
            continue
        needs = detector.needs
        if needs not in passed:
            passed[needs] = needs(text)
        if not passed[needs]:
            continue
        for match in detector.pattern.finditer(scanned):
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
