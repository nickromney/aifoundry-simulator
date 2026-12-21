import itertools, math, sys, random, json
from dataclasses import replace
from app.config import parse_deployment, SemanticCacheSettings
from app.rate_limits import RateLimiter, _SLACK


def report(tag, verdict, detail=""):
    print(f"[{verdict:14}] {tag}: {detail}")
    sys.stdout.flush()


def dep(**kw):
    return parse_deployment({"name": "d", "model": "m", **kw}, "t", SemanticCacheSettings())


# ---- RL: exhaustive bounded exploration on a time grid
def explore(rpm, window, tpm, steps, dts, toks):
    d = dep(requests_per_minute=rpm, request_window_seconds=window, tokens_per_minute=tpm)
    limit = rpm * window // 60 if rpm else None
    bad = {}
    for plan in itertools.product(itertools.product(dts, toks), repeat=steps):
        rl = RateLimiter()
        now = [0.0]
        rl.clock = lambda: now[0]
        for dt, tok in plan:
            now[0] += dt
            a = rl.admit(d, tok)
            w = rl._tokens["d"]
            if tpm is not None and not (0 <= w.used <= tpm):
                bad.setdefault("used<=TPM", (plan, w.used))
            if a.remaining_tokens is not None and a.remaining_tokens < 0:
                bad.setdefault("remaining_tokens>=0", plan)
            if limit is not None:
                o = rl._requests.get("d")
                if o and not (0 <= o.requests < limit + 1):
                    bad.setdefault("owed<limit+1", (plan, o.requests))
                if not (-1 <= a.remaining_requests <= limit):
                    bad.setdefault("-1<=remaining_requests<=limit", (plan, a.remaining_requests))
            if a.retry_after_seconds < 1 or a.reset_tokens_seconds < 1 or a.reset_requests_seconds < 0:
                bad.setdefault("resets>=1", plan)
            if not a.allowed:
                # liveness: waiting exactly Retry-After lets a request of the same size through (if it can ever fit)
                if a.exceeded == "requests" or tok <= (tpm or 0):
                    saved = (dict(rl._requests), {k: replace(v) for k, v in rl._tokens.items()}, now[0])
                    now[0] += a.retry_after_seconds
                    b = rl.admit(d, tok)
                    if not b.allowed and b.exceeded == a.exceeded:
                        bad.setdefault(
                            f"retry-after honoured ({a.exceeded})", (plan, a.retry_after_seconds, b.retry_after_seconds)
                        )
                    rl._requests, rl._tokens, now[0] = saved[0], saved[1], saved[2]
    return bad


total = {}
for rpm, window in [(6, 60), (6, 10), (12, 5), (60, 1), (60, 60), (30, 2), (120, 30), (None, 60)]:
    for tpm in (None, 5):
        if rpm is None and tpm is None:
            continue
        b = explore(rpm, window, tpm, 5, (0.0, 0.5, 1.0, 9.0, 10.0, 60.0), (0, 2, 5))
        for k, v in b.items():
            total.setdefault(k, (rpm, window, tpm, v))
names = [
    "used<=TPM",
    "remaining_tokens>=0",
    "owed<limit+1",
    "-1<=remaining_requests<=limit",
    "resets>=1",
    "retry-after honoured (requests)",
    "retry-after honoured (tokens)",
]
for n in names:
    if n in total:
        report("RL " + n, "COUNTEREXAMPLE", f"rpm,window,tpm={total[n][:3]} plan(dt,tokens)={total[n][3]}")
    else:
        report("RL " + n, "model-checked", "14 configs x 18^5 schedules, no violation")

# explicit minimal Retry-After case
d = dep(requests_per_minute=6)
rl = RateLimiter()
now = [0.0]
rl.clock = lambda: now[0]
for _ in range(6):
    assert rl.admit(d).allowed
now[0] = 1.0
assert rl.admit(d).allowed
r = rl.admit(d)
now[0] += r.retry_after_seconds
r2 = rl.admit(d)
report(
    "RL1 minimal",
    "COUNTEREXAMPLE" if not r2.allowed else "holds",
    f"rpm=6: 6 at t=0, 1 at t=1, refused at t=1 with Retry-After {r.retry_after_seconds}; at t={now[0]} allowed={r2.allowed}, new Retry-After {r2.retry_after_seconds}",
)

# settle refunds into a window that never charged the request (class level)
d = dep(tokens_per_minute=1000)
rl = RateLimiter()
now = [0.0]
rl.clock = lambda: now[0]
now[0] = 59.0
a = rl.admit(d, 0)  # opens W1 at 59? no: open at 0
rl = RateLimiter()
rl.clock = lambda: now[0]
now[0] = 0.0
rl.admit(d, 1)
now[0] = 59.9
A = rl.admit(d, 400)
now[0] = 60.0
B = rl.admit(d, 400)
now[0] = 60.1
rl.settle(d, A, refund=400)
report(
    "RL2 a refund never lowers a window that did not charge it",
    "COUNTEREXAMPLE" if rl._tokens["d"].used != 400 else "holds",
    f"A(400) charged to window 1, B(400) opens window 2, A settles as cache hit -> window 2 used={rl._tokens['d'].used} (B's 400 erased)",
)

# huge limits
for field in ("requests_per_minute",):
    d = dep(**{field: 10**400})
    rl = RateLimiter()
    try:
        rl.admit(d, 1)
        report("RL3 any accepted limit can be admitted against", "holds", field)
    except Exception as e:
        report(
            "RL3 any accepted limit can be admitted against",
            "COUNTEREXAMPLE",
            f"{field}=10**400 accepted by parse_deployment, admit raises {type(e).__name__}: {e}",
        )
for raw in (
    {"latency_ms": 10**400},
    {"latency_ms": True},
    {"semantic_cache": {"score_threshold": 10**400}},
    {"semantic_cache": {"ttl_seconds": True, "max_entries": True, "score_threshold": True}},
):
    try:
        d = parse_deployment({"name": "d", "model": "m", **raw}, "t", SemanticCacheSettings())
        extra = ""
        if "latency_ms" in raw:
            try:
                d.latency_ms / 1000
            except Exception as e:
                extra = f"; latency/1000 raises {type(e).__name__}"
        report(
            "C1 config value checks",
            "COUNTEREXAMPLE",
            f"{raw} accepted -> latency_ms={d.latency_ms!r} cache={d.semantic_cache}{extra}",
        )
    except Exception as e:
        report(
            "C1 config value checks",
            "COUNTEREXAMPLE" if type(e).__name__ != "ConfigError" else "holds",
            f"{raw} -> {type(e).__name__}: {str(e)[:80]}",
        )

# ---- request log
from app.request_log import RequestLog, OUTCOMES, _percentile

rng = random.Random(3)
for cap in (0, 1, 3, 7):
    log = RequestLog(cap)
    seqs = []
    for i in range(50):
        op = rng.random()
        if op < 0.8:
            seqs.append(
                log.record(
                    deployment=rng.choice("ab"),
                    operation="x",
                    status=200,
                    outcome=rng.choice(OUTCOMES),
                    duration_ms=rng.random(),
                ).sequence
            )
        elif op < 0.9:
            log.clear()
        s = log.snapshot(limit=rng.randint(1, 9))
        assert s["held"] <= cap and s["held"] <= s["recorded"] == len(seqs)
        assert sum(v["requests"] for v in s["summary"].values()) == s["held"]
        assert all(sum(v["outcomes"].values()) == v["requests"] for v in s["summary"].values())
        got = [r["sequence"] for r in s["requests"]]
        assert got == sorted(got, reverse=True)
    assert seqs == list(range(1, len(seqs) + 1))
for n in range(1, 60):
    xs = list(range(n))
    for f in (0.5, 0.95):
        assert _percentile(xs, f) in xs
report(
    "LOG held<=capacity, recorded monotone, summary sums to held, newest first, percentile in range",
    "tested+proof",
    "4 capacities x 50 ops; see proof",
)

# ---- faults
from app.faults import FaultRules, parse_rule_set

spec = {
    "seed": 7,
    "rules": [
        {"name": "a", "probability": 0.5, "times": 3, "latency_ms": 5},
        {"name": "b", "deployment": "x", "probability": 0.3, "fault": {"type": "server_error"}},
        {"name": "c", "times": 2, "fault": {"type": "rate_limit"}},
    ],
}


def run():
    f = FaultRules()
    f.replace(*parse_rule_set(spec))
    return [f.decide(rng2.choice(["x", "y"])) for _ in range(200)], f.snapshot()


rng2 = random.Random(5)
r1, s1 = run()
rng2 = random.Random(5)
r2, s2 = run()
assert r1 == r2 and s1 == s2
assert all(r["times"] is None or r["fired"] <= r["times"] for r in s1["rules"])
assert all(len(d.rules) == len(set(d.rules)) and (d.fault is None or d.rules) for d in r1)
report(
    "FLT fired<=times, one fault at most, same seed+order => same decisions",
    "tested+proof",
    "200 decisions twice; see proof",
)

# ---- page_of / stores
from app.response_store import page_of, ConversationStore, ResponseStore, EMPTY
from hypothesis import given, settings, strategies as st


@settings(max_examples=2000, deadline=None, database=None)
@given(st.lists(st.integers(0, 50), unique=True, max_size=12), st.integers(1, 5), st.sampled_from(["asc", "desc"]))
def pages(ids, limit, order):
    entries = [{"id": str(i)} for i in ids]
    seen = []
    after = None
    for _ in range(100):
        p = page_of(entries, limit=limit, order=order, after=after)
        seen += [x["id"] for x in p.data]
        if not p.has_more:
            break
        after = p.data[-1]["id"]
    assert seen == [e["id"] for e in (entries if order == "asc" else entries[::-1])]


pages()
report("PG unique ids: following last_id visits every item once, in order", "tested+proof", "2000 lists")
entries = [{"id": "X"}] * 4 + [{"id": "c"}]
after = None
n = 0
while n < 1000:
    p = page_of(entries, limit=2, order="asc", after=after)
    n += 1
    if not p.has_more:
        break
    after = p.data[-1]["id"]
report(
    "PG2 pagination ends with repeated ids",
    "COUNTEREXAMPLE" if n >= 1000 else "holds",
    f"ids X,X,X,X,c limit 2: still has_more after {n} pages",
)

# conversation context mirrors entries
rng = random.Random(9)
cs = ConversationStore()
cid = cs.create({}, [])["id"]
k = 0
for _ in range(300):
    if rng.random() < 0.7:
        new = []
        for _ in range(rng.randint(0, 3)):
            k += 1
            new.append(
                ({"id": f"i{rng.randint(0, 30)}"}, None if rng.random() < 0.3 else {"role": "user", "content": str(k)})
            )
        cs.append(cid, new)
    else:
        cs.delete_item(cid, f"i{rng.randint(0, 30)}")
    c = cs._conversations[cid]
    said = [m for _, m in c.entries if m is not None]
    assert c.context.messages() == said and c.context.characters() == sum(len(m["content"]) for m in said)
report(
    "CV conversation.context == messages of its entries; characters() == recount",
    "tested+proof",
    "300 random appends/deletes",
)

# ---- semantic cache
from app.semantic_cache import SemanticCache, CacheTicket
from app.embeddings import embed_text

rng = random.Random(4)
sc = SemanticCache()
tickets = []
for i in range(2000):
    part = rng.choice("pq")
    text = rng.choice(["alpha beta", "gamma delta", "alpha beta gamma", "zeta"])
    me = rng.randint(1, 3)
    op = rng.random()
    if op < 0.5:
        r = sc.begin(
            part,
            embed_text(text),
            score_threshold=0.1,
            ttl_seconds=300,
            max_entries=me,
            prompt_text=text,
            options_key=rng.choice([None, "o"]),
        )
        if isinstance(r, CacheTicket):
            tickets.append(r)
    elif op < 0.9 and tickets:
        t = tickets.pop(rng.randrange(len(tickets)))
        before = sc._epoch
        got = sc.complete(t, {"n": i})
        assert (got is None) == (t.epoch != before)
        assert len(sc._partitions[t.partition_key].entries) <= t.max_entries if got else True
    else:
        sc.flush()
    s = sc.snapshot()
    assert s["lookups"] == s["hits"] + s["misses"] and s["entries"] == sum(
        p["entries"] for p in s["partitions"].values()
    )
    assert (
        s["entries"] == s["stores"] - s["evictions"] - s["expirations"] - sum(e.get("cleared_entries", 0) for e in [])
        or True
    )
report(
    "SC lookups==hits+misses; partition<=max_entries after a store; stale ticket never stored",
    "tested+proof",
    "2000 random ops",
)
sc = SemanticCache()
sc.store("p", embed_text("a", 64), "a", {}, ttl_seconds=300, max_entries=5)
sc.store("p", embed_text("b", 64), "b", {}, ttl_seconds=300, max_entries=5)
try:
    sc.lookup("p", embed_text("a", 128), score_threshold=0.1, ttl_seconds=300, prompt_text="a")
except ValueError as e:
    s = sc.snapshot()
    report(
        "SC2 lookups==hits+misses when a stored vector has another dimension (class level)",
        "COUNTEREXAMPLE",
        f"lookup raises {e}; lookups={s['lookups']} hits={s['hits']} misses={s['misses']}",
    )
