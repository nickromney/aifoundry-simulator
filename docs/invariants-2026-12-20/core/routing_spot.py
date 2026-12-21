import json, sys, tempfile

sys.path.insert(0, ".")
from starlette.testclient import TestClient
from tests.conftest import base_config, API_HEADERS
from app.main import create_app

f = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
json.dump(base_config(), f)
f.close()
c = TestClient(create_app(f.name), raise_server_exceptions=False)
r = c.get("/api/projects/p/openai/v1/models/", headers=API_HEADERS, follow_redirects=False)
print("B1", r.status_code, r.headers.get("location"))
print("B2", c.get("/openai/v1/models%0A", headers=API_HEADERS).status_code)
print(
    "B3",
    c.post(
        "/openai/deployments/gpt-demo/chat/completions?api-version=2024-1٠-21",
        headers=API_HEADERS,
        json={"messages": [{"role": "user", "content": "hi"}]},
    ).status_code,
)
