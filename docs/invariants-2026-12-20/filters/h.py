import json, sys, tempfile, pathlib

sys.path.insert(0, ".")
sys.path.insert(0, "tests")
from starlette.testclient import TestClient
from app.main import create_app
import conftest

H = conftest.API_HEADERS


def client(cfg=None):
    d = pathlib.Path(tempfile.mkdtemp())
    p = d / "foundry.json"
    p.write_text(json.dumps(cfg or conftest.base_config()))
    return TestClient(create_app(p), raise_server_exceptions=False)


LANG = "/language/:analyze-text?api-version=2026-05-01"


def pii(c, text, **params):
    return c.post(
        LANG,
        headers=H,
        json={
            "kind": "PiiEntityRecognition",
            "parameters": params,
            "analysisInput": {"documents": [{"id": "1", "text": text}]},
        },
    )
