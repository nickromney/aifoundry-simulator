from common import *

c = client()
for m, p in [
    ("GET", "/openai/v1/models/"),
    ("POST", "/openai/v1/chat/completions/"),
    ("POST", "/openai/deployments/gpt-demo/chat/completions/?api-version=2024-10-21"),
    ("GET", "/api/projects/p/openai/v1/models/"),
    ("GET", "/foundry/health/"),
    ("GET", "/openai/v1/models%0A"),
    ("GET", "/openai/v1/responses/resp_x%0A"),
]:
    for h in ({}, API_HEADERS):
        r = c.request(m, p, headers=h, follow_redirects=False, content=b"{}")
        print(
            f"{m} {p!r} cred={bool(h)} -> {r.status_code} location={r.headers.get('location')!r} apim={'apim-request-id' in r.headers} body={r.text[:70]!r}"
        )
