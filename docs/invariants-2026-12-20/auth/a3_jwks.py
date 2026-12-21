from common import *
import jwt, asyncio, os
from email.message import Message
from app import http_client, auth
from cryptography.hazmat.primitives import serialization
from jwt.algorithms import RSAAlgorithm

V1 = "/openai/v1/models"
keys = Keypair("kid-one")


def H(t):
    return {"authorization": f"Bearer {t}"}


print("== 1. unknown kid: fetches per request (fresh cache)")
srv = JwksServer(keys)
c = client(entra_config())
c.app.state.foundry.jwks.send = srv
assert c.get(V1, headers=H(keys.token())).status_code == 200
print("after valid:", srv.requests)
for i in range(5):
    t = jwt.encode(
        {"iss": ISSUER},
        Keypair("x").private if i == 0 else keys.private,
        algorithm="RS256",
        headers={"kid": f"rand{i}"},
    )
    c.get(V1, headers=H(t))
print("after 5 unauthenticated unknown-kid tokens:", srv.requests, "(=1+5: one outbound fetch per bogus token)")

print("== 2. JWKS with a PRIVATE jwk entry")


class PrivSrv:
    def __call__(self, method, url, *, timeout):
        priv = json.loads(RSAAlgorithm.to_jwk(keys.private))
        return http_client.HttpResponse(200, Message(), json.dumps({"keys": [{**priv, "kid": "kid-one"}]}).encode())


c = client(entra_config())
c.app.state.foundry.jwks.send = PrivSrv()
r = c.get(V1, headers=H(keys.token()))
print("status", r.status_code, r.text[:80])

print("== 3. JWKS body oddities")


class Raw:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def __call__(self, method, url, *, timeout):
        return http_client.HttpResponse(self.status, Message(), self.body)


pub = keys.jwk()
cases = {
    "not json": b"<html>",
    "list": b"[]",
    "keys not list": b'{"keys":{}}',
    "keys of junk": b'{"keys":[1,null,"a",[],{}]}',
    "deep": b"[" * 300000,
    "kid list": json.dumps({"keys": [{**pub, "kid": ["kid-one"]}]}).encode(),
    "kid int 0": json.dumps({"keys": [{**pub, "kid": 0}]}).encode(),
    "alg list": json.dumps({"keys": [{**pub, "alg": ["RS256"]}]}).encode(),
    "use enc": json.dumps({"keys": [{**pub, "use": "enc"}]}).encode(),
    "n int": json.dumps({"keys": [{**pub, "n": 5}]}).encode(),
    "n missing": json.dumps({"keys": [{k: v for k, v in pub.items() if k != "n"}]}).encode(),
    "e huge": json.dumps({"keys": [{**pub, "e": "A" * 100000}]}).encode(),
    "e=1": json.dumps({"keys": [{**pub, "e": "AQ"}]}).encode(),
    "n tiny": json.dumps({"keys": [{**pub, "n": "Aw"}]}).encode(),
    "oth present": json.dumps({"keys": [{**pub, "d": "AQ", "oth": []}]}).encode(),
    "d only": json.dumps({"keys": [{**pub, "d": "AQ"}]}).encode(),
    "nan": b'{"keys":[NaN]}',
    "status 500": b"{}",
    "invalid utf8": b'{"keys":["\xff"]}',
    "big int": b'{"keys":[' + b"9" * 5000 + b"]}",
    "kid int 1 matches '1'?": json.dumps({"keys": [{**pub, "kid": 1}]}).encode(),
}
for name, body in cases.items():
    c = client(entra_config())
    c.app.state.foundry.jwks.send = Raw(body, 500 if name == "status 500" else 200)
    try:
        r = c.get(V1, headers=H(keys.token(headers={"kid": "1"}) if "kid int 1" in name else keys.token()))
        print(f"  {name:25s} -> {r.status_code} {r.text[:50]!r}")
    except Exception as e:
        print(f"  {name:25s} -> RAISED {type(e).__name__} {e}")

print("== 4. TTL / expiry / staleness")
srv = JwksServer(keys)
c = client(entra_config())
cache = c.app.state.foundry.jwks
cache.send = srv
c.get(V1, headers=H(keys.token()))
c.get(V1, headers=H(keys.token()))
print("2 valid requests, fetches:", srv.requests)
# expire by rewinding the timestamp
cache._jwks[JWKS_URI] = (cache._jwks[JWKS_URI][0] - 301, cache._jwks[JWKS_URI][1])
srv.fail = True
r = c.get(V1, headers=H(keys.token()))
print("expired cache + issuer down ->", r.status_code, "(fail closed; stale key not used) fetches:", srv.requests)
srv.fail = False
r = c.get(V1, headers=H(keys.token()))
print("issuer back ->", r.status_code, "fetches:", srv.requests)
# key removed at issuer within TTL: still accepted until TTL
srv.keypairs = []
r = c.get(V1, headers=H(keys.token()))
print("key revoked at issuer, within TTL ->", r.status_code, "(cached up to ttl) fetches:", srv.requests)
# ttl 0
cfg = entra_config()
cfg["auth"]["entra"]["jwks_cache_ttl_seconds"] = 0
srv = JwksServer(keys)
c = client(cfg)
c.app.state.foundry.jwks.send = srv
for _ in range(3):
    assert c.get(V1, headers=H(keys.token())).status_code == 200
print("ttl=0, 3 requests, fetches:", srv.requests)

print("== 5. concurrency: 50 concurrent verifications on cold cache -> fetch count")


async def conc():
    srv = JwksServer(keys)
    cache = auth.JwksCache(send=srv)
    res = await asyncio.gather(*[cache.jwks_key(JWKS_URI, "kid-one", 300) for _ in range(50)])
    print("  all got key:", all(k is not None for k in res), "fetches:", srv.requests)
    srv2 = JwksServer(keys)
    cache2 = auth.JwksCache(send=srv2)
    res = await asyncio.gather(*[cache2.jwks_key(JWKS_URI, f"nope{i}", 300) for i in range(50)])
    print("  50 concurrent unknown kids: fetches:", srv2.requests)


asyncio.run(conc())

print("== 6. PEM issuer: file rotated, then POST /foundry/management/reset")
pemdir = Path(tempfile.mkdtemp())
pem = pemdir / "issuer.pem"
old, new = Keypair("a"), Keypair("b")
pem.write_bytes(old.public_pem())
c = client(entra_config(issuer={"issuer": ISSUER, "public_key_file": str(pem)}))
print("  old key before rotation:", c.get(V1, headers=H(old.token())).status_code)
pem.write_bytes(new.public_pem())
print("  reset:", c.post("/foundry/management/reset", headers=ADMIN_HEADERS).status_code)
print(
    "  after rotate+reset: old-key token ->",
    c.get(V1, headers=H(old.token())).status_code,
    "| new-key token ->",
    c.get(V1, headers=H(new.token())).status_code,
)
# pem oddities
for name, data in {
    "garbage": b"hello",
    "empty": b"",
    "ec key": None,
    "private rsa": old.private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ),
}.items():
    if data is None:
        from cryptography.hazmat.primitives.asymmetric import ec

        data = (
            ec.generate_private_key(ec.SECP256R1())
            .public_key()
            .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        )
    p = pemdir / f"{name.replace(' ', '_')}.pem"
    p.write_bytes(data)
    c = client(entra_config(issuer={"issuer": ISSUER, "public_key_file": str(p)}))
    try:
        print(f"  pem {name:12s} ->", c.get(V1, headers=H(old.token())).status_code)
    except Exception as e:
        print(f"  pem {name:12s} -> RAISED {type(e).__name__} {e}")
p = pemdir / "gone.pem"
p.write_bytes(old.public_pem())
c = client(entra_config(issuer={"issuer": ISSUER, "public_key_file": str(p)}))
p.unlink()
print("  pem deleted after load ->", c.get(V1, headers=H(old.token())).status_code)
