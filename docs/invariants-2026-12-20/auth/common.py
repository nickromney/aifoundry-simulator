import sys, json, tempfile, time, base64
from pathlib import Path

REPO = "."
sys.path.insert(0, REPO)
from starlette.testclient import TestClient
from app.main import create_app
from tests.conftest import (
    base_config,
    API_KEY,
    ADMIN_KEY,
    API_HEADERS,
    ADMIN_HEADERS,
    CHAT_PATH,
    EMBEDDINGS_PATH,
    chat_body,
)
from tests.test_entra_auth import Keypair, JwksServer, entra_config, ISSUER, JWKS_URI, AUDIENCE, bearer

_tmp = Path(tempfile.mkdtemp(prefix="agentB-"))
_n = [0]


def client(config=None, raise_exc=False):
    _n[0] += 1
    p = _tmp / f"foundry{_n[0]}.json"
    p.write_text(json.dumps(config if config is not None else base_config()))
    c = TestClient(create_app(p), raise_server_exceptions=raise_exc)
    c.config_path = p
    return c


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()
