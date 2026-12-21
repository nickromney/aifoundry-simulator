from h import *
import time, re
from hypothesis import given, settings, strategies as st, HealthCheck
from app import pii
from app.pii import detect, redact, entity_payloads, RedactionPolicy, text_elements, _positions

frag = st.sampled_from(
    [
        "a@b.co",
        "jane@contoso.com",
        "555-0100",
        "555-010-0199",
        "+1 (555) 010-0199",
        "078-05-1120",
        "AB 12 34 56 C",
        "4111 1111 1111 1111",
        "192.0.2.1",
        "999.1.1.1",
        "[simulate:pii=Person:Jo]",
        "Jo",
        "[simulate:pii=Email:\u0301]",
        "[simulate:pii=IPAddress:😀]",
        "😀",
        "\u0301",
        "\u200d",
        "🇬🇧",
        "🇬",
        "\r\n",
        "\r",
        "\n",
        "👍🏽",
        "İ",
        "ß",
        "٣٣٣-٤٤٤٤",
        "\U0001d7d8",
        " ",
        ".",
        "-",
        "@",
        "1",
        "x",
        "\\",
        '"',
        "]",
        "[",
    ]
)
texts = st.lists(frag | st.characters(), max_size=25).map("".join)
kinds = st.sampled_from(["characterMask", "entityMask", "noMask", "syntheticReplacement"])
N = [0]


@settings(max_examples=20000, deadline=None, suppress_health_check=list(HealthCheck))
@given(texts, kinds, st.booleans())
def prop(text, kind, trig):
    N[0] += 1
    ents = detect(text, simulation_triggers=trig)
    end = 0
    for e in ents:
        assert e.length >= 1 and e.offset >= end, ("overlap/order", text)
        assert text[e.offset : e.offset + e.length] == e.text
        end = e.offset + e.length
    assert end <= len(text)
    red = redact(text, ents, [RedactionPolicy(kind, is_default=True)])
    assert len(red.masks) == len(ents)
    for (start, mask), e in zip(red.masks, ents):
        assert red.text[start : start + len(mask)] == mask
    if kind == "characterMask":
        assert len(red.text) == len(text)
        assert all(a == b or b == "*" for a, b in zip(text, red.text))
    if kind == "noMask":
        assert red.text == text
    # wire units
    u16 = text.encode("utf-16-le", "surrogatepass")
    p = entity_payloads(text, ents, "Utf16CodeUnit", redaction=red)
    ru16 = red.text.encode("utf-16-le", "surrogatepass")
    for w, e in zip(p, ents):
        assert u16[2 * w["offset"] : 2 * (w["offset"] + w["length"])].decode("utf-16-le", "surrogatepass") == e.text
        assert (
            ru16[2 * w["maskOffset"] : 2 * (w["maskOffset"] + w["maskLength"])].decode("utf-16-le", "surrogatepass")
            == w["mask"]
        )
    te = text_elements(text)
    assert te[0] == 0 and all(0 <= b - a <= 1 for a, b in zip(te, te[1:])) and len(te) == len(text) + 1
    if text:
        assert te[1] == 1
    # categories filter == filter-before
    # determinism of _Kinds across clear


prop()
print("prop cases", N[0])

# characterMask idempotence: detect(redacted) (triggers off) empty?
M = [0]


@settings(max_examples=20000, deadline=None, suppress_health_check=list(HealthCheck))
@given(texts)
def idem(text):
    M[0] += 1
    ents = detect(text)
    red = redact(text, ents, [RedactionPolicy(is_default=True)])
    again = detect(red.text)
    red2 = redact(red.text, again, [RedactionPolicy(is_default=True)])
    assert red2.text == red.text, (text, red.text, red2.text, again)


try:
    idem()
    print("idem ok", M[0])
except AssertionError as e:
    print("IDEM FAIL", e)
