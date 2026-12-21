from common import *
import copy, itertools, collections

cfg = base_config()
cfg["semantic_cache"]["enabled"] = True


def dep(name, model, kind="chat", **kw):
    return {
        "name": name,
        "model": model,
        "kind": kind,
        "latency_ms": 0,
        "content_filter": "default",
        "tokens_per_minute": 10**9,
        "requests_per_minute": 6 * 10**6,
        **kw,
    }


cfg["deployments"] = [
    dep("gpt-demo", "gpt-4o-mini"),
    dep("terra", "gpt-6.1-terra"),
    dep("luna", "gpt-5.6-luna"),
    dep("mistral", "Mistral-Large-3"),
    dep("phi", "Phi-4-mini-instruct"),
    dep("text-embedding-demo", "text-embedding-3-small", kind="embeddings", dimensions=256, content_filter=None),
]
c = client(cfg)
r = c.get("/foundry/management/deployments", headers=ADMIN_HEADERS)
assert r.status_code == 200, r.text
TOOL = {"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {}}}}
RTOOL = {"type": "function", "name": "f", "parameters": {"type": "object", "properties": {}}}
SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "s",
        "schema": {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "required": ["a"],
            "additionalProperties": False,
        },
        "strict": True,
    },
}
VALUES = [
    None,
    True,
    False,
    0,
    1,
    2,
    -1,
    8,
    10**400,
    -(10**400),
    2**63,
    0.5,
    1.0,
    -0.0,
    2.0000001,
    1e308,
    5e-324,
    "",
    "x",
    "none",
    "auto",
    "high",
    "max",
    "minimal",
    "1",
    "true",
    "ü\U0001f600?",
    [],
    [1],
    ["x"],
    [[]],
    [None],
    {},
    {"type": "x"},
    {"effort": "max"},
    {"effort": 5},
    {"type": "json_schema"},
    SCHEMA,
    {"format": SCHEMA},
    [TOOL],
    [RTOOL],
    [{"type": "function"}],
    {"type": "function", "function": {"name": "f"}},
    {"type": "function", "name": "f"},
    {"include_usage": True},
    {"id": "conv_x"},
    [{"role": "user", "content": [{"type": "text", "text": 5}]}],
    [{"role": "tool", "content": "x"}],
    [{"role": "²", "content": "x"}],
    [{"role": ["a"], "content": "x"}],
    [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi?"}]}],
    [{"type": "function_call_output", "call_id": 1, "output": {}}],
    "resp_" + "0" * 48,
    "conv_" + "a" * 32,
]
FIELDS = [
    "messages",
    "model",
    "input",
    "instructions",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "n",
    "temperature",
    "top_p",
    "presence_penalty",
    "frequency_penalty",
    "seed",
    "user",
    "stop",
    "stream",
    "stream_options",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "response_format",
    "reasoning_effort",
    "reasoning",
    "service_tier",
    "store",
    "metadata",
    "logprobs",
    "top_logprobs",
    "logit_bias",
    "verbosity",
    "text",
    "include",
    "truncation",
    "previous_response_id",
    "conversation",
    "dimensions",
    "encoding_format",
    "input_type",
    "prediction",
    "modalities",
    "audio",
    "functions",
    "function_call",
    "data_sources",
    "prompt_cache_key",
    "prompt_cache_retention",
    "safety_identifier",
    "user_security_context",
    "web_search_options",
    "background",
    "items",
    "²",
    "",
    "a.b.٣",
]
chat = {"messages": [{"role": "user", "content": "why?"}]}
routes = []
for d in ("gpt-demo", "terra", "luna", "mistral", "phi"):
    routes += [
        ("dep-chat/" + d, f"/openai/deployments/{d}/chat/completions?api-version=2024-10-21", chat),
        ("v1-chat/" + d, "/openai/v1/chat/completions", {**chat, "model": d}),
        ("proj-chat/" + d, "/api/projects/p/openai/v1/chat/completions", {**chat, "model": d}),
        ("models-chat/" + d, "/models/chat/completions", {**chat, "model": d}),
    ]
for d in ("gpt-demo", "terra", "luna"):
    routes += [
        ("v1-resp/" + d, "/openai/v1/responses", {"model": d, "input": "why?"}),
        ("proj-resp/" + d, "/api/projects/p/openai/v1/responses", {"model": d, "input": "why?"}),
    ]
routes += [
    ("dep-emb", "/openai/deployments/text-embedding-demo/embeddings?api-version=2024-10-21", {"input": "x"}),
    ("v1-emb", "/openai/v1/embeddings", {"model": "text-embedding-demo", "input": "x"}),
    ("models-emb", "/models/embeddings", {"model": "text-embedding-demo", "input": "x"}),
    ("proj-conv", "/api/projects/p/openai/v1/conversations", {}),
    ("v1-chat/emb", "/openai/v1/chat/completions", {**chat, "model": "text-embedding-demo"}),
    ("v1-emb/chat", "/openai/v1/embeddings", {"model": "gpt-demo", "input": "x"}),
]
n = 0
bad = collections.OrderedDict()
hist = collections.Counter()
noid = []


def send(label, path, body):
    global n
    n += 1
    try:
        r = c.post(path, headers=API_HEADERS, content=json.dumps(body).encode())
    except Exception as e:
        bad.setdefault((label.split("/")[0], type(e).__name__, str(e)[:80]), (label, body))
        return
    hist[r.status_code] += 1
    if r.status_code >= 500:
        bad.setdefault((label, r.status_code), (label, body))
    if "apim-request-id" not in r.headers:
        noid.append((label, r.status_code))
    ct = r.headers.get("content-type", "")
    if "json" in ct:
        try:
            r.json()
        except Exception as e:
            bad.setdefault((label, "unparseable json reply"), (label, body))
    elif r.status_code != 200 and r.content:
        bad.setdefault((label, "non-json error body", ct), (label, body))


for label, path, base in routes:
    send(label, path, base)
    for f in FIELDS:
        for v in VALUES:
            b = copy.deepcopy(base)
            b[f] = v
            send(label, path, b)
        if f in base:
            b = copy.deepcopy(base)
            del b[f]
            send(label, path, b)
    # two-field interactions around streaming/tools/format/effort
    for extra in (
        {"stream": True},
        {"tools": [TOOL]},
        {"tools": [RTOOL]},
        {"response_format": SCHEMA},
        {"text": {"format": {"type": "json_schema", "name": "s", "schema": SCHEMA["json_schema"]["schema"]}}},
        {"reasoning_effort": "none"},
        {"reasoning": {"effort": "none"}},
        {"reasoning_effort": "high"},
        {"stream": True, "stream_options": {"include_usage": True}},
    ):
        for f in (
            "max_tokens",
            "max_completion_tokens",
            "max_output_tokens",
            "temperature",
            "top_p",
            "tool_choice",
            "reasoning_effort",
            "reasoning",
            "n",
            "stop",
            "messages",
            "input",
        ):
            for v in VALUES:
                b = copy.deepcopy(base)
                b.update(copy.deepcopy(extra))
                b[f] = v
                send(label, path, b)
    # non-object bodies
    for v in VALUES:
        send(label, path, v)
print("requests:", n, "status histogram:", dict(sorted(hist.items())))
print("replies missing apim-request-id:", len(noid), noid[:5])
print("failures (distinct):", len(bad))
for k, (label, body) in list(bad.items())[:40]:
    print("  ", k, "| body:", json.dumps(body)[:200])
