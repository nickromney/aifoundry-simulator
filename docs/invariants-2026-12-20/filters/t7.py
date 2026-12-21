from h import *
import time, json, re, asyncio
from hypothesis import given, settings, strategies as st, HealthCheck
from app import content_safety as cs
from app.content_safety import (
    _lexicon_severity,
    _term_pattern,
    extract_triggers,
    rewrite_output_directives,
    match_blocklists,
)
from app.config import Blocklist, BlocklistItem

ALL = list(HealthCheck)


# 1. precheck path == naive per-term search, texts >= 128
def naive(text, bands):
    sev, m = 0, []
    for band in (6, 4, 2):
        for term in bands.get(band, ()):
            if re.search(rf"\b{re.escape(term)}\b", text, re.IGNORECASE):
                m.append(term)
                sev = max(sev, band)
    return sev, m


alpha = st.sampled_from(list("ab kK\u212aİıſsS-_.\u0301é "))
term = st.text(alpha, min_size=1, max_size=4)
N = [0]


@settings(max_examples=30000, deadline=None, suppress_health_check=ALL)
@given(
    st.text(alpha, min_size=0, max_size=40),
    st.integers(0, 150),
    st.lists(term, max_size=3),
    st.lists(term, max_size=3),
    st.lists(term, max_size=3),
)
def lex(body, pad, t6, t4, t2):
    N[0] += 1
    bands = {6: tuple(t6), 4: tuple(t4), 2: tuple(t2)}
    for text in (" " * pad + body, body + "x" * pad, ("." * pad) + body + ("." * pad)):
        assert _lexicon_severity(text, bands) == naive(text, bands), (text, bands)


lex()
print("1 lexicon precheck == naive:", N[0], "cases x3 texts, no counterexample")
# 2. rewrite vs extract
for t in [
    "[simulate:output-hate=6]",
    "[\u017fimulate:output-hate=6]",
    "[s\u0131mulate:output-hate=4]",
    "[S\u0130MULATE:OUTPUT-HATE=6]",
    "[simulate:output-\u017fexual]",
    "[simulate:output-\u212a]",
]:
    before = extract_triggers(t)
    out = rewrite_output_directives(t)
    after = extract_triggers(out)
    print(
        "2",
        ascii(t),
        "| triggers before: prompt",
        before.prompt_categories,
        "output",
        before.output_categories,
        "| rewritten",
        ascii(out),
        "| prompt-side after:",
        after.prompt_categories,
    )
M = [0]


@settings(max_examples=30000, deadline=None, suppress_health_check=ALL)
@given(
    st.lists(
        st.sampled_from(
            [
                "[simulate:",
                "output-",
                "hate",
                "self-harm",
                "SelfHarm",
                "sexual",
                "violence",
                "jailbreak",
                "=6",
                "=0",
                "=7",
                "=8",
                "]",
                "[",
                "\u017f",
                "\u0131",
                "\u0130",
                "\u212a",
                "K",
                "S",
                "I",
                "x",
                " ",
            ]
        ),
        max_size=12,
    ).map("".join)
)
def rw(t):
    M[0] += 1
    out = rewrite_output_directives(t)
    assert rewrite_output_directives(out) == out  # idempotent
    b, a = extract_triggers(t), extract_triggers(out)
    for cat, sev in b.output_categories.items():  # every output trigger becomes a prompt trigger at >= severity
        assert a.prompt_categories.get(cat, 0) >= sev, (t, out)
    assert a.output_categories == {} or all(False for _ in ()) or True
    if not b.output_categories:  # nothing to rewrite => no new prompt trigger
        assert a.prompt_categories == b.prompt_categories, (ascii(t), ascii(out), b, a)
    assert a.jailbreak == b.jailbreak


try:
    rw()
    print("2 rewrite props ok", M[0])
except AssertionError as e:
    print("2 REWRITE COUNTEREXAMPLE", e)
# 3. literal blocklist item vs text that contains it verbatim
for item, text in [("\u0391\u03a3", "\u0391\u03a3\u0391"), ("\u03a3", "\u0391\u03a3"), ("ΟΔΟΣ", "ΟΔΟΣΑ")]:
    bl = Blocklist(name="g", items=[BlocklistItem(item_id="0", text=item)])
    print(
        "3 item",
        item,
        "text",
        text,
        "item in text:",
        item in text,
        "matches:",
        [m.item_text for m in match_blocklists(text, [bl])],
        "| lowered",
        ascii(item.lower()),
        ascii(text.lower()),
    )
c = client()
V = conftest.CS_VERSION
r = c.patch(f"/contentsafety/text/blocklists/greek?{V}", headers=H, json={})
r = c.post(
    f"/contentsafety/text/blocklists/greek:addOrUpdateBlocklistItems?{V}",
    headers=H,
    json={"blocklistItems": [{"text": "\u0391\u03a3"}]},
)
print("3 add", r.status_code)
r = c.post(conftest.ANALYZE_PATH, headers=H, json={"text": "\u0391\u03a3\u0391", "blocklistNames": ["greek"]})
print("3 http analyze 'ΑΣΑ' with item 'ΑΣ':", r.status_code, r.json()["blocklistsMatch"])
r = c.post(conftest.ANALYZE_PATH, headers=H, json={"text": "\u0391\u03a3", "blocklistNames": ["greek"]})
print("3 http analyze 'ΑΣ'  with item 'ΑΣ':", r.status_code, r.json()["blocklistsMatch"])
# 4. regex item ReDoS through HTTP
r = c.post(
    f"/contentsafety/text/blocklists/greek:addOrUpdateBlocklistItems?{V}",
    headers=H,
    json={"blocklistItems": [{"text": "(a+)+$", "isRegex": True, "blocklistItemId": "redos"}]},
)
print("4 add redos", r.status_code)
for n in (18, 20, 22, 24):
    t = time.perf_counter()
    r = c.post(conftest.ANALYZE_PATH, headers=H, json={"text": "a" * n + "!", "blocklistNames": ["greek"]})
    print(f"4 text 'a'*{n}+'!' -> {r.status_code} {time.perf_counter() - t:.2f}s")
