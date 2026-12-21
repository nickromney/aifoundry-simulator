from common import *
from starlette.routing import Route, Mount
import re

c = client()
app = c.app
PUBLIC = {"/", "/openapi.json", "/foundry/health", "/foundry/startup"}
rows = []
for r in app.routes:
    if isinstance(r, Mount):
        print("MOUNT", r.path)
        continue
    path = re.sub(r"\{[^}]+\}", "x", r.path)
    for m in sorted(r.methods):
        for prefix in ("", "/api/projects/p"):
            if prefix and not path.startswith("/openai/v1"):
                continue
            for q in (
                "",
                "?api-version=2024-10-21",
                "?api-version=2024-05-01-preview",
                "?api-version=2026-05-01",
                "?api-version=v1",
            ):
                for hdrs in (
                    {},
                    {"api-key": "wrong"},
                    {"authorization": "Bearer wrong"},
                    {"x-foundry-admin-key": "wrong"},
                    {"api-key": ADMIN_KEY},
                    {"x-foundry-admin-key": API_KEY},
                ):
                    resp = c.request(
                        m,
                        prefix + path + q,
                        headers=hdrs,
                        content=b'{"model":"gpt-demo","messages":[{"role":"user","content":"hi"}]}',
                    )
                    rows.append((r.path, m, prefix, q, tuple(hdrs), resp.status_code))
bad = [x for x in rows if x[0] not in PUBLIC and x[5] not in (401, 404)]
print("total probes", len(rows), "routes", len({(x[0], x[1]) for x in rows}))
print("non-public answering other than 401/404 without credential:", bad[:20])
# which give 404 rather than 401 with no valid credential
n404 = sorted({(x[0], x[1], x[2], x[3]) for x in rows if x[0] not in PUBLIC and x[5] == 404})
for x in n404:
    print("404-before-auth:", x)
