from common import *
import traceback
from email.message import Message
from app import http_client
from jwt.algorithms import RSAAlgorithm

keys = Keypair("kid-one")


class Raw:
    def __init__(self, body):
        self.body = body

    def __call__(self, method, url, *, timeout):
        return http_client.HttpResponse(200, Message(), self.body)


priv = json.loads(RSAAlgorithm.to_jwk(keys.private))
for name, body in (
    ("private jwk", json.dumps({"keys": [{**priv, "kid": "kid-one"}]}).encode()),
    ("deep jwks", b"[" * 300000),
):
    c = client(entra_config(), raise_exc=True)
    c.app.state.foundry.jwks.send = Raw(body)
    try:
        c.get("/openai/v1/models", headers={"authorization": f"Bearer {keys.token()}"})
    except BaseException as e:
        tb = traceback.extract_tb(e.__traceback__)
        print(name, "->", type(e).__name__, str(e)[:100])
        print("   app frames:", [(Path(f.filename).name, f.lineno, f.name) for f in tb if "/app/" in f.filename][-3:])
