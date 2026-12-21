from h import *
import t9  # reuse nest
from t9 import nest, c
from app import json_body
from app.tools import closed_schema

for kw in ("properties", "items", "anyOfX"):
    for n in (450, 480, 495, 600, 900, 1500, 3000, 20000):
        if kw == "anyOfX":
            s = '{"type":"string"}'
            for _ in range(n):
                s = '{"anyOf":[%s]}' % s
            schema = '{"type":"object","properties":{"a":%s}}' % s
        else:
            schema = nest(n, kw)
        raw = (
            '{"model":"gpt-demo","input":"x","text":{"format":{"type":"json_schema","name":"s","strict":true,"schema":%s}}}'
            % schema
        )
        try:
            json_body.parse(raw.encode())
            parsed = "parses"
        except ValueError as e:
            parsed = f"parse refused ({e})"
        r = c.post("/api/projects/demo/openai/v1/responses", headers=H, content=raw)
        print(kw, n, parsed, "->", r.status_code, r.text[:90])
