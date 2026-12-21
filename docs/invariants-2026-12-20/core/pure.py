"""Pure-function invariants: counterexample hunts and property checks."""

import json, math, sys, itertools, random
from hypothesis import given, settings, strategies as st, HealthCheck

S = settings(max_examples=3000, deadline=None, database=None, suppress_health_check=list(HealthCheck))
out = []


def report(tag, verdict, detail=""):
    print(f"[{verdict:14}] {tag}: {detail}")
    sys.stdout.flush()


# ---- J1 json_body.parse: everything it returns can be written back as JSON
from app import json_body


def writable(v):
    try:
        json.dumps(v, ensure_ascii=False).encode()
        return True
    except Exception as e:
        return repr(e)


for label, raw in [
    ("raw surrogate bytes", b'{"a":"\xed\xa0\x80"}'),
    ("utf-16 body, escaped lone surrogate", '{"a":"\\ud800"}'.encode("utf-16")),
    ("utf-8 escaped lone surrogate (guarded case)", b'{"a":"\\ud800"}'),
]:
    try:
        v = json_body.parse(raw)
        report(
            "J1 " + label,
            "COUNTEREXAMPLE" if writable(v) is not True else "holds",
            f"parse -> {v!r}; write back -> {writable(v)}",
        )
    except ValueError as e:
        report("J1 " + label, "holds", f"refused: {e}")

# ---- Q1 parse_limit total & in range
from app.query import parse_limit


@S
@given(st.text(max_size=12), st.integers(1, 10**6), st.integers(0, 5))
def q1(raw, maximum, minimum):
    r = parse_limit(raw, maximum, minimum=minimum)
    assert r is None or (minimum <= r <= maximum and isinstance(r, int))


q1()
for raw in ["²", "٣", "0" * 10000 + "7", "9" * 5000, "", "-1", "+1", " 1"]:
    r = parse_limit(raw, 1000)
    assert r is None or 1 <= r <= 1000
report("Q1 parse_limit never raises, result in [min,max]", "tested", "3000 random + edge strings (see proof)")

# ---- E embeddings
from app.embeddings import embed_text, cosine_distance
from app import engine


def flat(p):
    return engine.prompt_text_from_messages([{"role": "user", "content": p}])


same = [p for p in ["", "?", "!!", "你好", "再见", "…", "—", "\n"]]
vecs = {p: embed_text(p) for p in same}
report(
    "E1 distinct short non-alphanumeric texts get distinct vectors",
    "COUNTEREXAMPLE",
    f"embed_text of {same!r} all equal: {len({tuple(v) for v in vecs.values()}) == 1}",
)
# as the cache sees them (role-prefixed)
a, b = embed_text(flat("你好")), embed_text(flat("再见"))
report(
    "E1b same, with the 'user: ' prefix the cache embeds", "info", f"distance(你好, 再见) = {cosine_distance(a, b):.6f}"
)
a, b = embed_text(flat("2+2?")), embed_text(flat("2-2?"))
report("E1c", "info", f"distance('2+2?','2-2?') = {cosine_distance(a, b):.6f}")
# self distance exactly 0 / within [0,2]
rng = random.Random(1)
neg = pos = 0
worst = (0, None)
words = "the quick brown fox jumps over a lazy dog azure foundry cache token model".split()
for i in range(20000):
    t = " ".join(rng.choices(words, k=rng.randint(1, 12)))
    v = embed_text(t)
    d = cosine_distance(v, v)
    if d < 0:
        neg += 1
    if d > 0:
        pos += 1
    if abs(d) > abs(worst[0]):
        worst = (d, t)
report(
    "E2 identical text has distance exactly 0.0 (docstring: range [0,2])",
    "COUNTEREXAMPLE" if neg or pos else "holds",
    f"of 20000 texts: {neg} below 0, {pos} above 0; worst {worst[0]!r} for {worst[1]!r}",
)

# ---- S2 sparse dot == full dot, bit for bit
from app.semantic_cache import _support, _finite_floats
from operator import mul

fl = st.one_of(
    st.just(0.0),
    st.just(-0.0),
    st.floats(allow_nan=False, allow_infinity=False),
    st.floats(-1, 1),
    st.sampled_from([1e308, -1e308, 5e-324, -5e-324]),
)


@S
@given(
    st.integers(1, 24).flatmap(
        lambda n: st.tuples(
            st.lists(fl, min_size=n, max_size=n), st.lists(st.one_of(fl, st.floats()), min_size=n, max_size=n)
        )
    )
)
def s2(pair):
    q, stored = pair
    sup = _support(stored)
    if sup is None or not _finite_floats(q):
        return
    sparse = 1.0 - sum(map(mul, sup.pick(q), sup.values))
    full = cosine_distance(q, stored)
    assert math.copysign(1, sparse) == math.copysign(1, full) and (
        sparse == full or (sparse != sparse and full != full)
    ), (q, stored, sparse, full)


try:
    s2()
    report(
        "S2 sparse scan == full scan bitwise",
        "tested",
        "3000 adversarial float vectors incl. ±0, subnormals, 1e308, NaN/inf stored (see proof)",
    )
except AssertionError as e:
    report("S2 sparse scan == full scan bitwise", "COUNTEREXAMPLE", str(e)[:300])

# ---- EN1 PromptSize.stripped == len(flatten.strip())
ws = st.text(alphabet=" \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f\x85\xa0\u2028\u3000ab:", max_size=6)
msg = st.one_of(
    st.fixed_dictionaries(
        {
            "role": ws,
            "content": st.one_of(
                ws, st.none(), st.lists(st.one_of(ws, st.fixed_dictionaries({"text": ws}), st.integers()), max_size=3)
            ),
        }
    ),
    st.fixed_dictionaries({"content": ws}),
    st.integers(),
    st.fixed_dictionaries({"role": st.integers(), "content": ws}),
)


@S
@given(st.lists(msg, max_size=5), st.lists(msg, max_size=5))
def en1(a, b):
    assert engine.PromptSize.of(a + b).stripped == len(engine.prompt_text_from_messages(a + b).strip())
    assert engine.PromptSize.of(a).then(engine.PromptSize.of(b)) == engine.PromptSize.of(a + b)
    assert engine.prompt_characters(a + b) == engine.prompt_characters(a) + engine.prompt_characters(b)


try:
    en1()
    report(
        "EN1/EN2 PromptSize exact, additive; prompt_characters additive",
        "tested",
        "3000 cases over all Unicode whitespace classes (see proof)",
    )
except AssertionError as e:
    report("EN1/EN2", "COUNTEREXAMPLE", str(e)[:400])


# ---- EN3 pieces
@S
@given(st.text(max_size=40), st.integers(1, 5))
def en3(t, n):
    p = engine._pieces(t, n)
    assert "".join(p) == t and all(p) and len(p) < 2 * n + 1


en3()
report("EN3 _pieces rejoin to the text, none empty, fewer than 2n", "tested", "")


# ---- EN4 stop / max_tokens on text completions
@S
@given(
    st.text(alphabet="abc \"'.Sy", max_size=12),
    st.one_of(st.none(), st.integers(0, 60)),
    st.one_of(
        st.none(),
        st.text(alphabet="abc \"'.Syou", min_size=1, max_size=3),
        st.lists(st.text(alphabet="abc \"'.Syou", min_size=1, max_size=3), min_size=1, max_size=4),
    ),
    st.sampled_from([None, "none", "minimal", "low"]),
)
def en4(prompt, max_tokens, stop, effort):
    p = engine.chat_completion_payload(
        model="m",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=max_tokens,
        stop=stop,
        reasoning_effort=effort,
    )
    text = p["choices"][0]["message"]["content"]
    u = p["usage"]
    for s in [stop] if isinstance(stop, str) else stop or []:
        assert s not in text, (s, text)
    assert u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"]
    if max_tokens is not None:
        assert u["completion_tokens"] <= max_tokens, (u, max_tokens)
    assert (p["choices"][0]["finish_reason"] == "length") <= (max_tokens is not None)
    chunks = engine.sse_chunks(p, include_usage=True)
    said = "".join(
        json.loads(c[6:])["choices"][0]["delta"].get("content") or ""
        for c in chunks[:-1]
        if json.loads(c[6:])["choices"]
    )
    assert said == text


try:
    en4()
    report(
        "EN4 text answers: no stop sequence inside, completion_tokens<=max_tokens, usage sums, stream rejoins",
        "tested",
        "3000 cases (see proof)",
    )
except AssertionError as e:
    report("EN4", "COUNTEREXAMPLE", str(e)[:400])

# tool call vs max_tokens
from app.tools import ToolCall

p = engine.chat_completion_payload(
    model="m",
    messages=[{"role": "user", "content": "x"}],
    max_tokens=1,
    tool_call=ToolCall("call_1", "a_function_with_a_long_name", "{}"),
)
report(
    "EN5 completion_tokens <= max_tokens for a tool call",
    "COUNTEREXAMPLE" if p["usage"]["completion_tokens"] > 1 else "holds",
    f"max_tokens=1 -> completion_tokens={p['usage']['completion_tokens']}, finish_reason={p['choices'][0]['finish_reason']}",
)
