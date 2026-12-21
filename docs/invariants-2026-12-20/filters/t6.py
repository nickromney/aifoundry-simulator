from h import *
import time, json, re
from app.tools import _TOOL_TRIGGER_RE

c = client()
CHAT = conftest.CHAT_PATH


def tool(name, params=None):
    return {"type": "function", "function": {"name": name, **({"parameters": params} if params else {})}}


def chat(content, tools, **kw):
    r = c.post(CHAT, headers=H, json={"messages": [{"role": "user", "content": content}], "tools": tools, **kw})
    try:
        return r.status_code, r.json()["choices"][0]["message"].get("tool_calls")
    except Exception:
        return r.status_code, r.text[:300]


def strict_ok(s):
    try:
        json.loads(s, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
        return True
    except ValueError as e:
        return f"INVALID ({e})"


# A NaN / Infinity in trigger JSON
for trig in [
    '[simulate:tool_call=f:{"a":NaN}]',
    '[simulate:tool_call=f:{"a":-Infinity}]',
    '[simulate:tool_call=f:{"a":1e999}]',
]:
    st, calls = chat(trig, [tool("f")])
    args = calls[0]["function"]["arguments"]
    print("A", trig, "->", st, repr(args), "strict JSON:", strict_ok(args))
# B two triggers / trailing '}]'
P = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
for content in [
    '[simulate:tool_call=f:{"city":"Oslo"}]',
    '[simulate:tool_call=f:{"city":"Oslo"}] then [simulate:tool_call=g:{"city":"Rome"}]',
    '[simulate:tool_call=f:{"city":"Oslo"}] note {x}]',
    '[simulate:tool_call=f:{"city":"Oslo"}x]',
]:
    print("B", content, "->", chat(content, [tool("f", P), tool("g", P)]))
# C duplicate tool names
print(
    "C dup names required:",
    chat(
        "hi",
        [
            tool("f", {"type": "object", "properties": {"one": {"type": "integer"}}, "required": ["one"]}),
            tool("f", {"type": "object", "properties": {"two": {"type": "integer"}}, "required": ["two"]}),
        ],
        tool_choice="required",
    ),
)
print(
    "C dup names named   :",
    chat(
        "hi",
        [
            tool("f", {"type": "object", "properties": {"one": {"type": "integer"}}, "required": ["one"]}),
            tool("f", {"type": "object", "properties": {"two": {"type": "integer"}}, "required": ["two"]}),
        ],
        tool_choice={"type": "function", "function": {"name": "f"}},
    ),
)
# D regex scaling
for n in (2000, 4000, 8000, 16000):
    s = "[simulate:tool_call=a:{" * n
    t = time.perf_counter()
    _TOOL_TRIGGER_RE.search(s)
    d1 = time.perf_counter() - t
    t = time.perf_counter()
    st, _ = chat(s, [tool("a")])
    d2 = time.perf_counter() - t
    print(f"D n={n} bytes={len(s)} regex={d1:.2f}s http={d2:.2f}s status={st}")
