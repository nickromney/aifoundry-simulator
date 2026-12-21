import json, os, sys, tempfile, copy

sys.path.insert(0, ".")
from starlette.testclient import TestClient
from tests.conftest import base_config, API_HEADERS, ADMIN_HEADERS, CHAT_PATH
from app.main import create_app


def report(tag, verdict, detail=""):
    print(f"[{verdict:14}] {tag}: {detail}")
    sys.stdout.flush()


def client(cfg=None):
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(cfg or base_config(), f)
    f.close()
    return TestClient(create_app(f.name), raise_server_exceptions=False)


def chat(c, prompt="hello", path=CHAT_PATH, **extra):
    return c.post(path, headers=API_HEADERS, json={"messages": [{"role": "user", "content": prompt}], **extra})


M = "/foundry/management"
PROJ = "/api/projects/demo/openai/v1"

# J1 over HTTP: lone surrogate reaches the reply
c = client()
for label, raw in [
    ("raw ED A0 80", b'{"messages":[{"role":"user","content":"hi \xed\xa0\x80"}]}'),
    ("utf-16", '{"messages":[{"role":"user","content":"hi \\ud800"}]}'.encode("utf-16")),
]:
    r = c.post(
        "/openai/deployments/gpt-nofilter/chat/completions?api-version=2024-10-21", headers=API_HEADERS, content=raw
    )
    report(
        "J1 http " + label,
        "COUNTEREXAMPLE" if r.status_code == 500 else "holds",
        f"status {r.status_code} {r.text[:80]!r}",
    )

# G6 FOUNDRY_LATENCY_MS
os.environ["FOUNDRY_LATENCY_MS"] = "²"
r = chat(client())
del os.environ["FOUNDRY_LATENCY_MS"]
report(
    "G6 FOUNDRY_LATENCY_MS that passes isdigit() is usable",
    "COUNTEREXAMPLE" if r.status_code == 500 else "holds",
    f"FOUNDRY_LATENCY_MS='²' -> status {r.status_code}",
)

# E2 identical prompt with score_threshold 0
cfg = base_config()
cfg["semantic_cache"]["score_threshold"] = 0.0
c = client(cfg)
miss = []
for p in [
    "token quick lazy quick the quick token cache cache jumps dog foundry",
    "what is the capital of france",
    "explain semantic caching to me please",
    "the quick brown fox jumps over a lazy dog",
    "azure foundry model token cache",
]:
    chat(c, p)
    r = chat(c, p)
    miss.append((r.headers.get("x-semantic-cache"), r.headers.get("x-semantic-cache-score")))
report(
    "E2 http: an identical prompt is a hit at score_threshold 0",
    "COUNTEREXAMPLE" if any(m[0] != "hit" for m in miss) else "holds",
    str(miss),
)

# M3 remaining_requests after lowering a limit; M4 fault rule naming a deleted deployment
c = client()
d = {"model": "gpt-4o-mini", "kind": "chat", "content_filter": None, "requests_per_minute": 60}
assert c.put(f"{M}/deployments/lim", headers=ADMIN_HEADERS, json=d).status_code == 201
P = "/openai/deployments/lim/chat/completions?api-version=2024-10-21"
for _ in range(10):
    assert chat(c, path=P).status_code == 200
c.put(f"{M}/deployments/lim", headers=ADMIN_HEADERS, json={**d, "requests_per_minute": 6})
r = chat(c, path=P)
snap = c.get(f"{M}/rate-limits", headers=ADMIN_HEADERS).json()["deployments"]["lim"]
report(
    "M3 requests owed never exceed the limit by more than one (remaining >= -1)",
    "COUNTEREXAMPLE" if snap["requests_used"] > snap["requests_per_window"] + 1 else "holds",
    f"after PUT 60->6 rpm: status {r.status_code}, retry-after {r.headers.get('retry-after')}, snapshot requests_used={snap['requests_used']} of {snap['requests_per_window']}",
)
assert (
    c.put(
        f"{M}/faults", headers=ADMIN_HEADERS, json={"rules": [{"name": "r", "deployment": "lim", "latency_ms": 1}]}
    ).status_code
    == 200
)
dele = c.delete(f"{M}/deployments/lim", headers=ADMIN_HEADERS).status_code
rules = c.get(f"{M}/faults", headers=ADMIN_HEADERS).json()["rules"]
again = c.put(
    f"{M}/faults", headers=ADMIN_HEADERS, json={"rules": [{k: v for k, v in rules[0].items() if k != "fired"}]}
)
report(
    "M4 every fault rule names a loaded deployment",
    "COUNTEREXAMPLE" if dele == 204 and rules else "holds",
    f"DELETE deployment -> {dele}; rule still names {rules[0]['deployment']!r}; PUT of that same rule set -> {again.status_code}",
)

# C1 over HTTP
c = client()
r1 = c.put(
    f"{M}/deployments/big",
    headers=ADMIN_HEADERS,
    content=b'{"model":"gpt-4o-mini","content_filter":null,"requests_per_minute":1' + b"0" * 400 + b"}",
)
r2 = chat(c, path="/openai/deployments/big/chat/completions?api-version=2024-10-21")
rl = c.get(f"{M}/rate-limits", headers=ADMIN_HEADERS)
report(
    "C1 http requests_per_minute=10^400",
    "COUNTEREXAMPLE" if r2.status_code == 500 else "holds",
    f"PUT {r1.status_code}; chat {r2.status_code}; GET rate-limits {rl.status_code}",
)
c = client()
r1 = c.put(
    f"{M}/deployments/slow",
    headers=ADMIN_HEADERS,
    content=b'{"model":"gpt-4o-mini","content_filter":null,"latency_ms":1' + b"0" * 400 + b"}",
)
r2 = chat(c, path="/openai/deployments/slow/chat/completions?api-version=2024-10-21")
report(
    "C1 http latency_ms=10^400",
    "COUNTEREXAMPLE" if r2.status_code == 500 else "holds",
    f"PUT {r1.status_code}; chat {r2.status_code}",
)
r1 = c.put(
    f"{M}/deployments/thr",
    headers=ADMIN_HEADERS,
    content=b'{"model":"gpt-4o-mini","semantic_cache":{"score_threshold":1' + b"0" * 400 + b"}}",
)
report(
    "C1 http score_threshold=10^400", "COUNTEREXAMPLE" if r1.status_code == 500 else "holds", f"PUT {r1.status_code}"
)
r1 = c.put(
    f"{M}/deployments/b",
    headers=ADMIN_HEADERS,
    json={"model": "gpt-4o-mini", "latency_ms": True, "semantic_cache": {"ttl_seconds": True, "max_entries": True}},
)
report(
    "C1 http booleans as integers",
    "COUNTEREXAMPLE" if r1.status_code in (200, 201) else "holds",
    f"PUT {r1.status_code} -> latency_ms={r1.json().get('latency_ms')!r} cache={r1.json().get('semantic_cache')}",
)

# M1 GET -> PUT round trip for every resource
c = client()
bad = []
st = c.get(f"{M}/status", headers=ADMIN_HEADERS).json()
urls = [f"{M}/deployments/{d['name']}" for d in c.get(f"{M}/deployments", headers=ADMIN_HEADERS).json()["deployments"]]
urls += [f"{M}/content-filters/{n}" for n in st["content_filters"]] + [f"{M}/blocklists/{n}" for n in st["blocklists"]]
urls += [f"{M}/blocklists/demo-blocklist/items/demo-blocklist-{i}" for i in (0, 1)]
for u in urls:
    g = c.get(u, headers=ADMIN_HEADERS)
    p = c.put(u, headers=ADMIN_HEADERS, json=g.json())
    g2 = c.get(u, headers=ADMIN_HEADERS)
    if not (g.status_code == 200 and p.status_code == 200 and p.json() == g.json() == g2.json()):
        bad.append((u, g.status_code, p.status_code, p.text[:120]))
report(
    "M1 a GET body is a PUT body, and the PUT changes nothing",
    "COUNTEREXAMPLE" if bad else "tested",
    f"{len(urls)} resources; {bad}",
)

# RS3 output filter blocks a non-message last item
cfg = base_config()
cfg["blocklists"][0]["items"].append({"text": "z*", "is_regex": True})
c = client(cfg)
tool = {"type": "function", "name": "f", "parameters": {"type": "object", "properties": {}}}
r = c.post(
    "/openai/v1/responses",
    headers=API_HEADERS,
    json={"model": "gpt-demo", "input": "hello", "tools": [tool], "tool_choice": "required"},
)
report(
    "RS3 the output filter only ever blocks a message item",
    "COUNTEREXAMPLE" if r.status_code == 500 else "holds",
    f"regex item 'z*' + forced tool call -> {r.status_code} {r.text[:100]!r}",
)
c = client(base_config())
r = c.post(
    "/openai/v1/responses",
    headers=API_HEADERS,
    json={"model": "gpt-demo", "input": "hello [simulate:output-hate=6]", "tools": [tool], "tool_choice": "required"},
)
report("RS3b same with an output trigger", "info", f"{r.status_code} {r.text[:80]!r}")

# EN5 over HTTP
c = client()
name = "a_function_with_quite_a_long_name"
r = chat(
    c,
    path="/openai/deployments/gpt-nofilter/chat/completions?api-version=2024-10-21",
    max_tokens=1,
    tools=[{"type": "function", "function": {"name": name}}],
    tool_choice="required",
)
u = r.json().get("usage", {})
report(
    "EN5 http completion_tokens <= max_tokens",
    "COUNTEREXAMPLE" if u.get("completion_tokens", 0) > 1 else "holds",
    f"status {r.status_code} max_tokens=1 usage.completion_tokens={u.get('completion_tokens')}",
)

# PG2 over HTTP: conversation with repeated ids
c = client()
conv = c.post(
    f"{PROJ}/conversations",
    headers=API_HEADERS,
    json={
        "items": [{"type": "function_call", "id": "fc_same", "call_id": "c1", "name": "f", "arguments": "{}"}] * 4
        + [{"type": "message", "role": "user", "content": "end"}]
    },
)
cid = conv.json().get("id")
after = None
pages = 0
while pages < 50:
    q = f"?order=asc&limit=2" + (f"&after={after}" if after else "")
    p = c.get(f"{PROJ}/conversations/{cid}/items{q}", headers=API_HEADERS).json()
    pages += 1
    if not p.get("has_more"):
        break
    after = p["last_id"]
report(
    "PG2 http following last_id ends",
    "COUNTEREXAMPLE" if pages >= 50 else "holds",
    f"create {conv.status_code}; {pages} pages fetched, has_more still {p.get('has_more')}",
)
d = c.delete(f"{PROJ}/conversations/{cid}/items/fc_same", headers=API_HEADERS)
left = c.get(f"{PROJ}/conversations/{cid}/items?order=asc", headers=API_HEADERS).json()["data"]
report(
    "PG3 deleting one item id removes one item",
    "COUNTEREXAMPLE" if len(left) != 4 else "holds",
    f"DELETE one id -> {d.status_code}; {len(left)} of 5 items left",
)

# I1 every request that reaches a runner leaves a record
c = client()
before = c.get(f"{M}/requests", headers=ADMIN_HEADERS).json()["recorded"]
r = c.post(
    "/openai/deployments/gpt-nofilter/chat/completions?api-version=2024-10-21",
    headers=API_HEADERS,
    content=b'{"messages":[{"role":"user","content":"hi \xed\xa0\x80"}]}',
)
after_ = c.get(f"{M}/requests", headers=ADMIN_HEADERS).json()["recorded"]
report(
    "I1 every request that reaches a runner leaves one record",
    "COUNTEREXAMPLE" if after_ == before else "holds",
    f"request answered {r.status_code}; recorded {before} -> {after_}",
)
