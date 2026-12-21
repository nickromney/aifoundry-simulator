from common import *
import re, itertools, dataclasses, asyncio
from starlette.routing import Route, Mount, Match
from app import state as S

c = client()
app = c.app
routes = [r for r in app.routes if isinstance(r, Route)]
print(
    "== 1. shadowing: for each later route, does an EARLIER route fully match one of its concrete paths (same method)?"
)
SAMPLES = [
    "x",
    "a:b",
    "x:addOrUpdateBlocklistItems",
    "x:removeBlocklistItems",
    "blocklistItems",
    "items",
    "input_items",
    "cancel",
    "models",
    "responses",
    "conversations",
    "chat",
    "completions",
    "embeddings",
    "events",
    "a.b",
    "x y",
    "%2F",
    "é",
    "a\n",
]
shadow = []
for j, later in enumerate(routes):
    names = re.findall(r"\{([^}:]+)(?::[^}]+)?\}", later.path)
    for combo in itertools.product(SAMPLES, repeat=len(names)):
        path = later.path
        for nm, val in zip(names, combo):
            path = re.sub(r"\{" + nm + r"(?::[^}]+)?\}", val.replace("\\", "\\\\"), path, count=1)
        for m in later.methods:
            scope = {"type": "http", "path": path, "method": m, "root_path": ""}
            if later.matches(scope)[0] != Match.FULL:
                continue
            first = next(r for r in app.routes if r.matches(scope)[0] == Match.FULL)
            if first is not later:
                shadow.append((m, path, getattr(first, "path", first), later.path))
print("   routes:", len(routes), "shadowed instances:", len(shadow))
for s in sorted(set((a, d, c_) for a, b, c_, d in shadow))[:20]:
    print(
        "    later",
        s[1],
        "shadowed by",
        s[2],
        f"[{s[0]}]",
        "e.g.",
        next(b for a, b, c_, d in shadow if d == s[1] and c_ == s[2]),
    )
dups = [
    k for k, v in __import__("collections").Counter((r.path, m) for r in routes for m in r.methods).items() if v > 1
]
print("   duplicate (path, method):", dups)
print("   any route with HEAD:", [r.path for r in routes if "HEAD" in r.methods])

print("== 2. 404/405 and apim-request-id by path class")


def show(m, p, h=None):
    r = c.request(m, p, headers=h or {})
    print(
        f"   {m:6s} {p!r:62s} -> {r.status_code} ct={r.headers.get('content-type')!r} apim={'apim-request-id' in r.headers} allow={r.headers.get('allow')} body={r.text[:60]!r}"
    )


for m, p in [
    ("GET", "/nope"),
    ("HEAD", "/openai/v1/models"),
    ("PUT", "/openai/v1/models"),
    ("GET", "/api/projects"),
    ("GET", "/api/projects/"),
    ("GET", "/api/projects/p"),
    ("GET", "/api/projects/p/nope"),
    ("GET", "/api/projects/p/openai/v1"),
    ("GET", "/api/projects/p/openai/v1/nope"),
    ("GET", "/api/projects/p/openai/v1x/models"),
    ("GET", "/api/projects/a/b/openai/v1/models"),
    ("GET", "/api/projects//openai/v1/models"),
    ("GET", "/api/projects/p/openai/v1/models%0A"),
    ("GET", "/openai/v1/models%0A"),
    ("GET", "/api/projects/p/foundry/health"),
    ("GET", "/api/projects/p/api/projects/q/openai/v1/models"),
    ("GET", "/foundry"),
    ("GET", "/foundry/"),
    ("GET", "/foundry/nope"),
    ("POST", "/foundry/health"),
    ("HEAD", "/foundry/health"),
    ("HEAD", "/"),
    ("POST", "/"),
    ("GET", "/foundry/console"),
    ("GET", "/foundry/console/"),
    ("GET", "/foundry/console/../../main.py"),
    ("GET", "/foundry/console/%2e%2e/%2e%2e/main.py"),
    ("POST", "/foundry/console/"),
    ("GET", "/openapi.json"),
    ("POST", "/openapi.json"),
    ("GET", "//openai/v1/models"),
    ("GET", "/openai/v1/models/"),
    ("GET", "/OPENAI/v1/models"),
    ("GET", "/foundryx"),
    ("GET", "/foundry/management/reset"),
    ("GET", "/foundry/management/deployments/"),
    ("OPTIONS", "/openai/v1/models"),
    ("GET", "/api/projects/p/openai/v1/embeddings"),
    ("POST", "/api/projects/p/openai/v1/embeddings"),
]:
    show(m, p, API_HEADERS if "foundry" not in p else ADMIN_HEADERS)
r = c.get("/api/projects/p%0A/openai/v1/conversations/conv_aaaaaaaaaaaaaaaaaaaa/items", headers=API_HEADERS)
print("   project name with newline:", r.status_code, r.text[:160])

print("== 3. reset: every AppState field replaced or carried over as documented")
st0 = app.state.foundry
c.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello"))
c.post("/openai/v1/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": "hi"})
c.post("/api/projects/p/openai/v1/conversations", headers=API_HEADERS, json={})
c.put("/foundry/management/faults", headers=ADMIN_HEADERS, json={"rules": []})
c.put("/foundry/management/blocklists/extra", headers=ADMIN_HEADERS, json={"description": "d"})
c.put("/foundry/management/deployments/added", headers=ADMIN_HEADERS, json={"model": "gpt-4o-mini", "kind": "chat"})
st0.reasoning_made.append("rs_x")
before_names = c.get("/foundry/management/status", headers=ADMIN_HEADERS).json()
r = c.post("/foundry/management/reset", headers=ADMIN_HEADERS)
st1 = app.state.foundry
print("   reset ->", r.status_code, r.json())
for f in dataclasses.fields(S.AppState):
    a, b = getattr(st0, f.name), getattr(st1, f.name)
    print(
        f"   {f.name:16s} same object: {a is b}",
        "" if f.name not in ("jwks", "started_at") else "(documented carry-over)",
    )
print("   blocklists attr same object:", st0.blocklists is st1.blocklists)
after = c.get("/foundry/management/status", headers=ADMIN_HEADERS).json()
print(
    "   before:",
    before_names["deployments"],
    before_names["blocklists"],
    "| after:",
    after["deployments"],
    after["blocklists"],
)
print(
    "   stored responses after:",
    st1.responses.count(),
    "requests logged after:",
    len(st1.requests.snapshot(100, None).get("requests", [])),
    "reasoning_made:",
    len(st1.reasoning_made),
)
# config becomes invalid -> 409 and state untouched
c.config_path.write_text("{")
r = c.post("/foundry/management/reset", headers=ADMIN_HEADERS)
print("   invalid config ->", r.status_code, r.json()["error"]["code"], "| state unchanged:", app.state.foundry is st1)
c.config_path.unlink()
r = c.post("/foundry/management/reset", headers=ADMIN_HEADERS)
print("   config file deleted ->", r.status_code, r.text[:120])
print("   reset without admin key ->", c.post("/foundry/management/reset").status_code)
