from h import *
import re, sys, unicodedata
from hypothesis import given, settings, strategies as st, HealthCheck
from app import pii
from app.pii import _KINDS, _positions, text_elements, detect, _DETECTORS, _luhn_valid, PiiEntity, CONFIDENCE, _PRIORITY

# A. every code point: kind is one ASCII letter; UTF-16 units table right; \d => int() works
bad = 0
for cp in range(0x110000):
    ch = chr(cp)
    k = _KINDS[cp]
    assert isinstance(k, str) and len(k) == 1 and k in "jzrscno"
    units = _positions(ch, "Utf16CodeUnit")[1]
    assert units == len(ch.encode("utf-16-le", "surrogatepass")) // 2, cp
    if re.match(r"\d", ch):
        int(ch)
print("A exhaustive over 0x110000 code points: ok; cache size now", len(_KINDS), "(<= 8192)")


# B. gated detect == ungated detect
def ungated(text):
    cands = pii._trigger_candidates(text)
    for d in _DETECTORS:
        for m in d.pattern.finditer(text):
            v = m.group(0)
            if d.validate is None or d.validate(v):
                cands.append(PiiEntity(v, d.category, m.start(), len(v), CONFIDENCE[d.category]))
    cands.sort(key=lambda e: (e.offset, -e.length, _PRIORITY[e.category]))
    out = []
    end = -1
    for e in cands:
        if e.offset >= end:
            out.append(e)
            end = e.offset + e.length
    return out


frag = st.sampled_from(
    [
        "a@b.co",
        "٣٣٣-٤٤٤٤",
        "\U0001d7d8\U0001d7d8\U0001d7d8-\U0001d7d8\U0001d7d8\U0001d7d8\U0001d7d8",
        "١.١.١.١",
        "４１１１ １１１１ １１１１ １１１１",
        "AB １２ ３４ ５６ C",
        "²³",
        "Ⅷ",
        "@",
        "x",
        " ",
        "-",
        ".",
    ]
)
n = [0]


@settings(max_examples=20000, deadline=None, suppress_health_check=list(HealthCheck))
@given(st.lists(frag | st.characters(), max_size=12).map("".join))
def gate(t):
    n[0] += 1
    assert detect(t) == ungated(t), ascii(t)


gate()
print("B gated == ungated:", n[0], "cases")
print(
    "B unicode-digit entities:",
    [(e.category, e.text) for e in detect("٣٣٣-٤٤٤٤ ١.١.١.١ ４１１１ １１１１ １１１１ １１１１")],
)


# C. categories filter equals filtering all candidates before overlap resolution
@settings(max_examples=10000, deadline=None, suppress_health_check=list(HealthCheck))
@given(
    st.lists(
        st.sampled_from(
            [
                "a@b.co",
                "555-0100",
                "192.0.2.1",
                "4111 1111 1111 1111",
                "[simulate:pii=Person:a@b]",
                "[simulate:pii=Email:55]",
                "078-05-1120",
                " ",
                ".",
                "1",
                "-",
            ]
        ),
        max_size=8,
    ).map("".join),
    st.sets(st.sampled_from(pii.CATEGORIES)),
)
def cats(t, wanted):
    cands = [e for e in pii._trigger_candidates(t)]
    for d in _DETECTORS:
        for m in d.pattern.finditer(t):
            v = m.group(0)
            if d.validate is None or d.validate(v):
                cands.append(PiiEntity(v, d.category, m.start(), len(v), CONFIDENCE[d.category]))
    cands = [e for e in cands if e.category in wanted]
    cands.sort(key=lambda e: (e.offset, -e.length, _PRIORITY[e.category]))
    out = []
    end = -1
    for e in cands:
        if e.offset >= end:
            out.append(e)
            end = e.offset + e.length
    assert detect(t, wanted) == out


cats()
print("C category filter ok")
