from h import *
import time, json
from jsonschema import Draft202012Validator as V

c = client()


def closed(props, **kw):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False, **kw}


def resp(schema, strict=True):
    body = {
        "model": "gpt-demo",
        "input": "x",
        "text": {"format": {"type": "json_schema", "name": "s", "strict": strict, "schema": schema}},
    }
    t = time.perf_counter()
    r = c.post("/openai/v1/responses", headers=H, json=body)
    return r, time.perf_counter() - t


# A. strict-accepted schemas whose reply does not fit (HTTP)
for name, schema in {
    "ref chain": closed(
        {"a": {"$ref": "#/$defs/b"}}, **{"$defs": {"b": {"$ref": "#/$defs/c"}, "c": {"type": "string"}}}
    ),
    "ref ~1": closed({"s": {"$ref": "#/$defs/a~1b"}}, **{"$defs": {"a/b": {"type": "string"}}}),
    "ref list index": closed({"p": {"$ref": "#/properties/u/anyOf/0"}, "u": {"anyOf": [{"type": "string"}]}}),
    "ref #": closed({"me": {"anyOf": [{"$ref": "#"}, {"type": "null"}]}}),
    "required extra": {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": ["a", "b"],
        "additionalProperties": False,
    },
    "9 objects": (lambda f: f(f, 9))(lambda f, n: closed({"a": f(f, n - 1)}) if n else {"type": "string"}),
}.items():
    r, dt = resp(schema)
    out = r.json().get("output_text") if r.status_code == 200 else r.text[:200]
    errs = [e.message for e in V(schema).iter_errors(json.loads(out))] if r.status_code == 200 else None
    print(f"A[{name}] {r.status_code} output_text={out} judge={errs}")


# B. fan-out through $ref: size = fan**levels, request stays small
def fan(width, levels):
    defs = {f"L{i}": closed({f"p{j}": {"$ref": f"#/$defs/L{i + 1}"} for j in range(width)}) for i in range(levels - 1)}
    defs[f"L{levels - 1}"] = {"type": "string"}
    return closed({"r": {"$ref": "#/$defs/L0"}}, **{"$defs": defs})


for width, levels in ((8, 5), (8, 6), (8, 7)):
    s = fan(width, levels)
    r, dt = resp(s)
    print(
        f"B fan width={width} levels={levels} request={len(json.dumps(s))}B status={r.status_code} reply={len(r.content)}B {dt:.2f}s"
    )


# C. nested arrays minItems 8
def arr(n):
    return {"type": "array", "minItems": 8, "items": arr(n - 1)} if n else {"type": "string"}


for n in (5, 6, 7):
    s = closed({"a": arr(n)})
    r, dt = resp(s)
    print(f"C arrays depth={n} request={len(json.dumps(s))}B status={r.status_code} reply={len(r.content)}B {dt:.2f}s")
