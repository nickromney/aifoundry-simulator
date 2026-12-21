import json, sys, tempfile, time

sys.path.insert(0, ".")
from starlette.testclient import TestClient
from tests.conftest import base_config, API_HEADERS, ADMIN_HEADERS
from app.main import create_app


def client(cfg=None):
    f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump(cfg or base_config(), f)
    f.close()
    return TestClient(create_app(f.name), raise_server_exceptions=False)


# RS3 with an output-only blocklist
cfg = base_config()
cfg["blocklists"].append({"name": "out", "items": [{"text": "z*", "is_regex": True}]})
cfg["content_filters"][0]["output_blocklists"] = ["out"]
c = client(cfg)
tool = {"type": "function", "name": "f", "parameters": {"type": "object", "properties": {}}}
r = c.post(
    "/openai/v1/responses",
    headers=API_HEADERS,
    json={"model": "gpt-demo", "input": "hello", "tools": [tool], "tool_choice": "required"},
)
print("RS3 output-only regex 'z*' + forced tool call ->", r.status_code, r.text[:60])
r = c.post(
    "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21",
    headers=API_HEADERS,
    json={
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [{"type": "function", "function": {"name": "f"}}],
        "tool_choice": "required",
    },
)
print(
    "   chat, same ->", r.status_code, json.dumps(r.json()["choices"][0])[:200] if r.status_code == 200 else r.text[:80]
)
# agent A spot checks
c = client()
L = "/language/:analyze-text?api-version=2026-05-01"
doc = '{"content":"hello\\njane@contoso.com"}'
r = c.post(
    L,
    headers=API_HEADERS,
    json={"kind": "PiiEntityRecognition", "analysisInput": {"documents": [{"id": "1", "language": "en", "text": doc}]}},
)
red = r.json()["results"]["documents"][0]["redactedText"] if r.status_code == 200 else r.text[:200]
ok = True
try:
    json.loads(red)
except Exception as e:
    ok = repr(e)
print("A1 PII mask of JSON text:", r.status_code, repr(red), "| still JSON:", ok)
r = c.post(
    "/openai/deployments/gpt-nofilter/chat/completions?api-version=2024-10-21",
    headers=API_HEADERS,
    json={
        "messages": [{"role": "user", "content": '[simulate:tool_call=f:{"a":NaN}]'}],
        "tools": [{"type": "function", "function": {"name": "f"}}],
    },
)
print(
    "A5 tool args:",
    r.status_code,
    r.json()["choices"][0]["message"].get("tool_calls", [{}])[0].get("function")
    if r.status_code == 200
    else r.text[:100],
)


def nest(d):
    s = {"type": "string"}
    for _ in range(d):
        s = {"type": "array", "minItems": 8, "items": s}
    return {"type": "object", "properties": {"a": s}, "required": ["a"], "additionalProperties": False}


for d in (5, 6):
    t = time.perf_counter()
    r = c.post(
        "/openai/v1/responses",
        headers=API_HEADERS,
        json={
            "model": "gpt-nofilter",
            "input": "x",
            "text": {"format": {"type": "json_schema", "name": "n", "strict": True, "schema": nest(d)}},
        },
    )
    print(
        f"A9 minItems 8 nested {d}: status {r.status_code}, reply {len(r.content) / 1e6:.2f} MB, {time.perf_counter() - t:.2f}s"
    )
s = {"type": "string"}
for _ in range(1500):
    s = {"type": "object", "properties": {"a": s}}
body = {
    "model": "gpt-nofilter",
    "input": "x",
    "text": {"format": {"type": "json_schema", "name": "n", "strict": True, "schema": s}},
}
print(
    "A10 1500-deep strict schema: project",
    c.post("/api/projects/demo/openai/v1/responses", headers=API_HEADERS, json=body).status_code,
    "account",
    c.post("/openai/v1/responses", headers=API_HEADERS, json=body).status_code,
)
r = c.post(
    "/contentsafety/text/blocklists/demo-blocklist:addOrUpdateBlocklistItems?api-version=2024-09-01",
    headers=API_HEADERS,
    json={"blocklistItems": [{"text": "a{99999999999}", "isRegex": True}]},
)
print("A11 regex a{99999999999}:", r.status_code)
r = c.put(
    "/foundry/management/blocklists/demo-blocklist/items/x",
    headers=ADMIN_HEADERS,
    json={"text": "a{99999999999}", "is_regex": True},
)
print("A11b same via management PUT:", r.status_code)
