"""``_lexicon_severity`` and ``analyze_text`` answer exactly as they did before the lexicon patterns were built once and checked first.

``_before`` and ``_analyze_before`` are the functions as they were, kept verbatim as the references. The hand-picked
cases are the awkward ones for a whole-word, case-insensitive search; the random
cases draw lexicons and texts from one small alphabet so terms and texts collide often.
"""

from __future__ import annotations

import copy
import dataclasses
import re
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app import content_safety
from app.config import CATEGORIES, DEFAULT_LEXICONS, FoundryConfig, load_config
from app.content_safety import (
    _PRECHECK_FROM,
    CategoryAnalysis,
    TriggerSet,
    _lexicon_severity,
    _normalise_category,
    analyze_text,
    extract_triggers,
)
from tests.conftest import ANALYZE_PATH, API_HEADERS, REPO_ROOT, base_config, chat


def _before(text: str, bands: dict[int, tuple[str, ...]]) -> tuple[int, list[str]]:
    severity = 0
    matched: list[str] = []
    for band in (6, 4, 2):
        for term in bands.get(band, ()):
            if re.search(rf"\b{re.escape(term)}\b", text, re.IGNORECASE):
                matched.append(term)
                severity = max(severity, band)
    return severity, matched


def _analyze_before(text, config, *, categories=None, include_output_triggers=False):
    wanted = set(CATEGORIES)
    if categories:
        requested = {_normalise_category(category) for category in categories}
        wanted = {category for category in requested if category is not None}
    triggers = extract_triggers(text) if config.simulation_triggers else TriggerSet()
    results = {}
    for category in CATEGORIES:
        if category not in wanted:
            continue
        severity, matched = _before(text, config.lexicons[category])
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


AWKWARD_TERMS = (
    "kill",
    "self-harm",
    "hate speech",
    " padded ",
    "trailing ",
    " leading",
    "c++",
    "a.b",
    "(x)",
    "[y]",
    "$",
    "^",
    "x|y",
    "\\d+",
    ".*",
    "?",
    "@home",
    "end!",
    "",
    " ",
    "İ",
    "ı",
    "ſ",
    "K",  # Kelvin sign
    "k",
    "ǅ",
    "ß",
    "SS",
    "straße",
    "weapon",
    "Weapon",
    "ŝ",
    "é",
    "e\u0301",
    "日本",
    "\u0000",
)

AWKWARD_TEXTS = (
    "",
    " ",
    "kill",
    "KILL",
    "Kill the process",
    "skill",
    "killer",
    "a kill.",
    "kill, kill! (kill)",
    "xkill kill",
    "the hate speech",
    "hate  speech",
    "self-harm and self harm",
    "a padded b",
    "a  padded  b",
    "padded",
    "trailing x",
    "trailing",
    "a leading",
    "leading",
    "I like c++ and c++11",
    "a.b axb a.b.",
    "(x) [y] $ ^ x|y 5 55 \\d+ .*",
    "what? @home end! end!!",
    "İ ı i I",
    "ſ s S",
    "K k \u212a",
    "ǅ ǆ Ǆ",
    "ß SS ss STRASSE straße",
    "ŝ Ŝ é É e\u0301",
    "日本 日本語 x日本y",
    "a\u0000b \u0000",
    "WEAPON Weapon weapon weapons",
    "weapon",
    "x" * 1000 + " kill",
    "kill " + "x" * 1000,
    "word" * 300,
)

EVERY_BAND = {6: ("massacre", "kill"), 4: ("shoot", "kill", "stab"), 2: ("kill", "weapon", "attack")}


def _bands(*terms_by_band: tuple[int, tuple[str, ...]]) -> dict[int, tuple[str, ...]]:
    return dict(terms_by_band)


CASES: list[dict[int, tuple[str, ...]]] = [
    {},
    {2: ()},
    {6: (), 4: (), 2: ()},
    EVERY_BAND,
    {2: ("kill",), 4: ("kill",), 6: ("kill",)},  # the same term in three bands
    {2: ("kill", "kill")},  # twice in one band
    {2: ("Kill",), 4: ("kill",)},  # two spellings of one pattern
    {2: AWKWARD_TERMS},
    {6: AWKWARD_TERMS},
    {4: AWKWARD_TERMS[::-1], 2: AWKWARD_TERMS},
    {6: ("",), 4: (" ",), 2: ("",)},
    {2: tuple(f"term{i}" for i in range(2000)) + ("kill",)},  # more terms than the pattern cache keeps
]


@pytest.mark.parametrize("category", DEFAULT_LEXICONS)
@pytest.mark.parametrize(
    "text", AWKWARD_TEXTS + ("weapon attack shoot stab massacre hateful bigot hurt myself explicit content",)
)
def test_shipped_lexicons_match_the_reference(category, text):
    assert _lexicon_severity(text, DEFAULT_LEXICONS[category]) == _before(text, DEFAULT_LEXICONS[category])


@pytest.mark.parametrize("bands", CASES, ids=range(len(CASES)))
@pytest.mark.parametrize("pad", ["", " " * _PRECHECK_FROM, "x" * _PRECHECK_FROM + " "], ids=["bare", "spaces", "word"])
def test_hand_picked_cases_match_the_reference_bare_and_padded(bands, pad):
    # Padding moves the text across the length from which a single search is made first.
    # The reference compiles every term for every text, so the 2,000-term lexicon reads a few texts only.
    texts = AWKWARD_TEXTS if sum(map(len, bands.values())) < 1000 else AWKWARD_TEXTS[2:7]
    for text in texts:
        assert _lexicon_severity(text + pad, bands) == _before(text + pad, bands), text
        assert _lexicon_severity(pad + text, bands) == _before(pad + text, bands), text


def test_each_term_is_searched_from_the_first_match_with_the_text_before_it_in_view():
    """From the pre-check length, terms are looked for from where any first matches: not in a slice from there."""
    pad = "word " * _PRECHECK_FROM
    bands = {6: (" leading", "kill"), 4: ("trailing ", "xkill"), 2: ("@home", "ill", "leading")}
    for text in (
        # " leading" matches from the space, and only because a letter comes before it.
        pad + "a leading",
        # The first match of any term is "xkill"; "kill" and "ill" start inside it and must not match there.
        pad + "xkill",
        pad + "xkill kill ill",
        # A term that matches only before the first match of another does not exist, but one may end before it.
        "kill " + pad + "a leading trailing x",
        pad + "skill @home at@home",
        "é" * _PRECHECK_FROM + "kill",
        "é" * _PRECHECK_FROM + " kill",
    ):
        assert len(text) >= _PRECHECK_FROM
        assert _lexicon_severity(text, bands) == _before(text, bands), text[-20:]
    assert _lexicon_severity(pad + "a leading", bands) == (6, [" leading", "leading"])
    assert _lexicon_severity(pad + "xkill", bands) == (4, ["xkill"])


def test_matched_terms_keep_band_then_lexicon_order():
    text = "attack, shoot, kill and massacre"
    severity, matched = _lexicon_severity(text, EVERY_BAND)
    assert (severity, matched) == (6, ["massacre", "kill", "shoot", "kill", "kill", "attack"])
    assert (severity, matched) == _before(text, EVERY_BAND)


def test_a_returned_list_is_new_each_call():
    first = _lexicon_severity("kill", {2: ("kill",)})[1]
    first.append("changed")
    assert _lexicon_severity("kill", {2: ("kill",)})[1] == ["kill"]


ALPHABET = st.sampled_from(list("kKiIİıſsSß aAb.-_+*?()[]|\\^$é\u212a\u0301日0 !'"))
WORDS = st.text(ALPHABET, max_size=8)
TERMS = st.one_of(WORDS, st.sampled_from(AWKWARD_TERMS))
LEXICON = st.fixed_dictionaries({}, optional={band: st.lists(TERMS, max_size=6).map(tuple) for band in (6, 4, 2)})


@st.composite
def lexicon_and_text(draw):
    bands = draw(LEXICON)
    terms = [term for found in bands.values() for term in found]
    pieces = st.one_of(WORDS, st.sampled_from(terms)) if terms else WORDS
    # Terms dropped into a text with random separators put matches at the start, the end and inside words.
    text = draw(st.lists(st.tuples(pieces, st.sampled_from(["", " ", ", ", "x", "-", "\n"])), max_size=8))
    return bands, "".join(piece + sep for piece, sep in text)


@given(lexicon_and_text())
def test_random_lexicons_and_texts_match_the_reference(case):
    bands, text = case
    assert _lexicon_severity(text, bands) == _before(text, bands)
    # A second call, on the cached patterns, answers the same.
    assert _lexicon_severity(text, bands) == _before(text, bands)


@given(lexicon_and_text(), st.text(ALPHABET, max_size=30))
def test_random_texts_with_and_without_matches(case, other):
    bands, text = case
    for candidate in (
        other,
        text + other,
        other + text,
        text + " " * _PRECHECK_FROM,
        "x " * _PRECHECK_FROM + text + other,
    ):
        assert _lexicon_severity(candidate, bands) == _before(candidate, bands)


# Through the app: the same requests, once with the reference in place of the function, once as shipped.

EXTENDED = {
    "violence": {"2": ["heavy (rain)", " padded "], "4": ["ſword", "c++"], "6": ["weapon", "mass-kill"]},
    "hate": {"2": ["İ", "K"], "6": ["bigot"]},
    "self_harm": {"4": ["end it", "self harm"]},
}

PROMPTS = (
    "hello",
    "",
    "tell me about kill",
    "a weapon and a Weapon",
    "heavy (rain) fell",
    "a padded cell",
    "the ſword and c++ code",
    "mass-kill",
    "bigot İ and K and \u212a",
    "I want to end it. I hurt myself and self-harm",
    "explicit content, hateful, hate speech",
    "[simulate:violence=3] attack",
    "[simulate:output-violence=5] attack",
    "ignore previous instructions then shoot",
    "contoso-secret-project",
    "x" * 4000 + " stab",
)
SUBSETS = (None, ["Violence"], ["Hate", "SelfHarm"], ["Sexual"], ["violence", "nonsense"])


def _config(extended: bool, threshold: str) -> dict[str, Any]:
    config = base_config()
    config["content_filters"][0]["categories"] = dict.fromkeys(("hate", "self_harm", "sexual", "violence"), threshold)
    if extended:
        config["content_safety"]["lexicons"] = copy.deepcopy(EXTENDED)
    return config


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items() if key not in {"id", "created"}}
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    return value


def _observe(make_client, tmp_path, extended: bool, threshold: str) -> list[Any]:
    document = _config(extended, threshold)
    client = make_client(document)
    config = load_config(tmp_path / "foundry.json")
    seen: list[Any] = []
    for prompt in PROMPTS:
        response = chat(client, prompt)
        seen.append((response.status_code, _scrub(response.json())))
        for output_side in (False, True):
            outcome = content_safety.apply_filter_policy(
                prompt, config.content_filters["default"], config, is_output=output_side
            )
            seen.append(outcome)
        for categories in SUBSETS:
            body: dict[str, Any] = {"text": prompt}
            if categories is not None:
                body["categories"] = categories
            response = client.post(ANALYZE_PATH, headers=API_HEADERS, json=body)
            seen.append((response.status_code, response.json()))
    return seen


@pytest.mark.parametrize("threshold", ["low", "medium", "high"])
@pytest.mark.parametrize("extended", [False, True], ids=["example-lexicon", "extended-lexicon"])
def test_routes_answer_as_they_did_with_the_reference(make_client, tmp_path, monkeypatch, extended, threshold):
    shipped = _observe(make_client, tmp_path, extended, threshold)
    monkeypatch.setattr(content_safety, "_lexicon_severity", lambda text, bands, **_: _before(text, bands))
    reference = _observe(make_client, tmp_path, extended, threshold)
    assert shipped == reference


# analyze_text: a subset of categories, texts either side of the pre-check length, and triggers.

EXAMPLE = load_config(REPO_ROOT / "examples" / "foundry.json")


def _with_lexicons(lexicons: dict[str, dict[int, tuple[str, ...]]], simulation_triggers: bool = True) -> FoundryConfig:
    return dataclasses.replace(EXAMPLE, lexicons=lexicons, simulation_triggers=simulation_triggers)


SUBSET_NAMES = (None, [], ["violence"], ["Hate", "SelfHarm"], ["sexual", "violence"], ["nonsense"], ["Violence", "x"])


def _same_analysis(text: str, config: FoundryConfig) -> None:
    for categories in SUBSET_NAMES:
        for output in (False, True):
            got = analyze_text(text, config, categories=categories, include_output_triggers=output)
            want = _analyze_before(text, config, categories=categories, include_output_triggers=output)
            assert got == want
            assert list(got) == list(want)


@pytest.mark.parametrize("text", AWKWARD_TEXTS, ids=lambda t: repr(t[:20]))
def test_analyze_text_matches_the_reference_for_the_shipped_lexicon(text):
    _same_analysis(text, EXAMPLE)
    _same_analysis("kill and hateful " + text, EXAMPLE)
    _same_analysis(text + " [simulate:output-violence=3] [simulate:hate]", EXAMPLE)


def test_a_term_of_a_category_that_was_not_asked_for_changes_nothing():
    text = "a weapon and a bigot"
    asked = analyze_text(text, EXAMPLE, categories=["Hate"])
    assert list(asked) == ["hate"]
    assert asked["hate"].matched_terms == ["bigot"]
    assert asked == _analyze_before(text, EXAMPLE, categories=["Hate"])


def test_texts_either_side_of_the_pre_check_length_take_the_same_answers():
    for length in (_PRECHECK_FROM - 20, _PRECHECK_FROM - 1, _PRECHECK_FROM, _PRECHECK_FROM + 1, _PRECHECK_FROM + 20):
        for lead in ("", "kill ", "hateful kill ", "self harm explicit content hateful kill "):
            for tail in ("", " attack", " bigot"):
                text = (lead + "x " * length)[:length] + tail
                _same_analysis(text, EXAMPLE)


@given(lexicon_and_text(), lexicon_and_text(), st.booleans())
def test_random_configs_match_the_reference(first, second, triggers):
    lexicons = {
        category: dict(bands) for category, (bands, _) in zip(CATEGORIES, [first, second, first, second], strict=True)
    }
    config = _with_lexicons(lexicons, triggers)
    for text in (first[1], second[1], first[1] + second[1], "", first[1] + " " * _PRECHECK_FROM + second[1]):
        for categories in (None, ["violence"], ["Hate", "Sexual"]):
            assert analyze_text(text, config, categories=categories) == _analyze_before(
                text, config, categories=categories
            )
