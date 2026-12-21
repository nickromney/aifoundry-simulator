from common import *
import jwt, hmac, hashlib, traceback

keys = Keypair("kid-one")


def mk(**kw):
    c = client(entra_config(**kw))
    c.app.state.foundry.jwks.send = JwksServer(keys)
    return c


c = mk()
V1 = "/openai/v1/models"


def probe(name, token, cl=c, extra=None):
    if callable(token):
        try:
            token = token()
        except Exception as e:
            print(f"{name:55s} -> (could not mint: {type(e).__name__} {e})")
            return
    h = {"authorization": f"Bearer {token}"}
    h.update(extra or {})
    try:
        r = cl.get(V1, headers=h)
        print(f"{name:55s} -> {r.status_code} {r.text[:70]!r}")
    except Exception as e:
        print(f"{name:55s} -> RAISED {type(e).__name__}: {str(e)[:80]}")


now = int(time.time())
base = {"iss": ISSUER, "aud": AUDIENCE, "oid": "system-assigned", "exp": now + 600}
probe("valid", lambda: keys.token())
# alg none
probe(
    "alg none unsigned + empty sig",
    b64(json.dumps({"alg": "none", "kid": "kid-one"}).encode()) + "." + b64(json.dumps(base).encode()) + ".",
)
# HS256 with public key as secret (PEM and JWK n)
pem = keys.public_pem()
hdr = b64(json.dumps({"alg": "HS256", "kid": "kid-one", "typ": "JWT"}).encode())
pl = b64(json.dumps(base).encode())
sig = b64(hmac.new(pem, f"{hdr}.{pl}".encode(), hashlib.sha256).digest())
probe("HS256 keyed with RSA public PEM", f"{hdr}.{pl}.{sig}")
for alg in ("RS384", "RS512", "PS256"):
    probe(f"{alg} signed by trusted key", jwt.encode(base, keys.private, algorithm=alg, headers={"kid": "kid-one"}))
# claims
probe("no exp", lambda: keys.token(exp=None))
probe("exp string", lambda: keys.token(exp=str(now + 600)))
probe("exp huge int 10**400", lambda: keys.token(exp=10**400))
probe("exp float", lambda: keys.token(exp=now + 600.5))
probe("exp expired beyond skew", lambda: keys.token(exp=now - 61))
probe("exp expired within skew (60s) [accepted by design]", lambda: keys.token(exp=now - 30))
probe("exp bool True", lambda: keys.token(exp=True))
probe("exp list", lambda: keys.token(exp=[now + 600]))
probe("exp Infinity", lambda: keys.token(exp=float("inf")))
probe("exp -Infinity", lambda: keys.token(exp=float("-inf")))
probe("exp NaN", lambda: keys.token(exp=float("nan")))
probe("nbf Infinity", lambda: keys.token(nbf=float("inf")))
probe("iat Infinity", lambda: keys.token(iat=float("inf")))
probe("nbf future", lambda: keys.token(nbf=now + 600))
probe("nbf string", lambda: keys.token(nbf="x"))
probe("iat future", lambda: keys.token(iat=now + 6000))
probe("iat string", lambda: keys.token(iat="x"))
probe("no aud", lambda: keys.token(aud=None))
probe("aud wrong", lambda: keys.token(aud="https://evil"))
probe("aud list incl. right", lambda: keys.token(aud=["x", AUDIENCE]))
probe("aud int", lambda: keys.token(aud=5))
probe("aud dict", lambda: keys.token(aud={"a": 1}))
probe("aud nested list", lambda: keys.token(aud=[[AUDIENCE]]))
probe("no iss", lambda: keys.token(iss=None))
probe("iss list [ISSUER]", lambda: keys.token(iss=[ISSUER]))
probe("iss dict", lambda: keys.token(iss={"a": 1}))
probe("iss int", lambda: keys.token(iss=1))
probe("oid list / no sub", lambda: keys.token(oid=["system-assigned"], sub=None))
probe("oid int, sub valid str", lambda: keys.token(oid=7, sub="system-assigned"))
probe("oid '' -> sub fallback", lambda: keys.token(oid="", sub="system-assigned"))
probe("oid 0 -> sub fallback", lambda: keys.token(oid=0, sub="system-assigned"))
probe("sub int", lambda: keys.token(oid=None, sub=5))
probe("no oid no sub", lambda: keys.token(oid=None, sub=None))
probe("kid missing", lambda: jwt.encode(base, keys.private, algorithm="RS256"))
probe("kid int", lambda: jwt.encode(base, keys.private, algorithm="RS256", headers={"kid": 5}))
probe("kid unknown", lambda: jwt.encode(base, keys.private, algorithm="RS256", headers={"kid": "zz"}))
probe("kid ''", lambda: jwt.encode(base, keys.private, algorithm="RS256", headers={"kid": ""}))
other = Keypair("kid-one")
probe("right kid, wrong key", other.token())
probe(
    "jwk header embedded (attacker key)",
    lambda: jwt.encode(base, other.private, algorithm="RS256", headers={"kid": "kid-one", "jwk": other.jwk()}),
)
probe(
    "jku header",
    lambda: jwt.encode(base, other.private, algorithm="RS256", headers={"kid": "kid-one", "jku": "http://evil/jwks"}),
)
probe("crit header", lambda: keys.token(headers={"crit": ["x"], "x": 1}))
probe("b64=false header", lambda: keys.token(headers={"b64": False}))
# payload not an object
for name, raw in [
    ("payload list", b"[1]"),
    ("payload string", b'"a"'),
    ("payload not json", b"{"),
    ("payload 5000-digit int", b'{"exp":' + b"9" * 5000 + b"}"),
]:
    probe(name, f"{b64(json.dumps({'alg': 'RS256', 'kid': 'kid-one'}).encode())}.{b64(raw)}.{b64(b'sig')}")
for depth in (500, 2000, 20000, 200000):
    deep = b"[" * depth
    probe(
        f"payload nested {depth}",
        f"{b64(json.dumps({'alg': 'RS256', 'kid': 'kid-one'}).encode())}.{b64(b'{"a":' + deep)}.{b64(b'sig')}",
    )
    probe(f"header nested {depth}", f"{b64(b'{"alg":"RS256","a":' + deep)}.{b64(b'{}')}.{b64(b'sig')}")
    probe(f"header nested {depth}, no alg first", f"{b64(b'{"a":' + deep)}.{b64(b'{}')}.{b64(b'sig')}")
# non-entra config: same deep token, key path
c2 = client()
probe("no-entra: jwt-shaped bearer", keys.token(), cl=c2)
# api-key valid + bad JWT bearer under entra
probe("entra: valid api-key + invalid JWT bearer", "a.b.c", extra={"api-key": API_KEY})
probe(
    "entra: valid api-key + alg-none JWT bearer",
    b64(json.dumps({"alg": "none"}).encode()) + "." + b64(json.dumps(base).encode()) + ".",
    extra={"api-key": API_KEY},
)
# keyless
ck = mk(disable_local_auth=True)
for h in (
    {"api-key": API_KEY},
    {"authorization": f"Bearer {API_KEY}"},
    {"ocp-apim-subscription-key": API_KEY},
    {"x-foundry-admin-key": ADMIN_KEY},
    {},
):
    for path, m in (
        (V1, "GET"),
        ("/contentsafety/text/blocklists?api-version=2024-09-01", "GET"),
        ("/language/:analyze-text?api-version=2026-05-01", "POST"),
    ):
        r = ck.request(m, path, headers=h, content=b"{}")
        assert r.status_code == 401, (h, path, r.status_code)
print(
    "keyless: all key creds -> 401 on 3 surfaces; token ->",
    ck.get(V1, headers={"authorization": f"Bearer {keys.token()}"}).status_code,
)
