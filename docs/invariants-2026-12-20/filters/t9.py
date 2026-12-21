from h import *
import time, json, sys
from hypothesis import given, settings, strategies as st, HealthCheck

c = client()
V = conftest.CS_VERSION


# (c) closed_schema runs before check_schema on a project endpoint with strict:true
def nest(n, kw):
    s = '{"type":"string"}'
    for _ in range(n):
        s = '{"type":"object","%s":%s}' % (kw, '{"a":%s}' % s if kw != "items" else s)
    return s


for path in ("/api/projects/demo/openai/v1/responses", "/openai/v1/responses"):
    for kw in ("properties", "items"):
        for n in (60, 200, 320, 450):
            raw = (
                '{"model":"gpt-demo","input":"x","text":{"format":{"type":"json_schema","name":"s","strict":true,"schema":%s}}}'
                % nest(n, kw)
            )
            r = c.post(path, headers=H, content=raw)
            print("(c)", path, kw, "levels", n, "->", r.status_code, r.text[:110].replace("\n", " "))
print("recursion limit", sys.getrecursionlimit())
