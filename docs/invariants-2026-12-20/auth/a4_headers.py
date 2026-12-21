from common import *
import asyncio
from hypothesis import given, settings, strategies as st, HealthCheck

keys = Keypair("kid-one")
TOK = keys.token().encode()
plain = client().app
ent_c = client(entra_config())
ent_c.app.state.foundry.jwks.send = JwksServer(keys)
ent = ent_c.app


async def call(app, method, path, headers, body=b"", query=b""):
    out = {}
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode("utf-8", "surrogateescape") if isinstance(path, str) else path,
        "query_string": query,
        "headers": headers,
        "server": ("t", 80),
        "client": ("c", 1),
        "scheme": "http",
        "root_path": "",
    }
    sent = [False]

    async def receive():
        if sent[0]:
            return {"type": "http.disconnect"}
        sent[0] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(m):
        if m["type"] == "http.response.start":
            out["status"] = m["status"]
            out["headers"] = m["headers"]
        elif m["type"] == "http.response.body":
            out["body"] = out.get("body", b"") + m.get("body", b"")

    try:
        await app(scope, receive, send)
    except Exception as e:
        out["exc"] = repr(e)[:200]
    return out


def run(app, method, path, headers, **kw):
    return asyncio.run(call(app, method, path, headers, **kw))


hv = st.binary(max_size=60).filter(lambda b: b"\n" not in b and b"\r" not in b and b"\0" not in b)
jwtish = st.builds(lambda a, b, c: a + b"." + b + b"." + c, hv, hv, hv)
pref = st.sampled_from([b"Bearer ", b"bearer ", b"BEARER  ", b"Bearer\t", b"Bearer", b"", b"Basic "])
names = st.sampled_from(
    [b"authorization", b"api-key", b"ocp-apim-subscription-key", b"x-foundry-admin-key", b"x-ms-client-request-id"]
)
val = st.one_of(
    hv, jwtish, st.builds(lambda p, v: p + v, pref, st.one_of(hv, jwtish, st.just(API_KEY.encode()), st.just(TOK)))
)
targets = [
    ("GET", "/openai/v1/models", b""),
    ("POST", "/contentsafety/text:analyze", b"api-version=2024-09-01"),
    ("POST", "/language/:analyze-text", b"api-version=2026-05-01"),
    ("GET", "/foundry/management/status", b""),
    ("POST", CHAT_PATH.split("?")[0], b"api-version=2024-10-21"),
]
count = [0]
bad = []


@settings(max_examples=3000, deadline=None, suppress_health_check=list(HealthCheck), database=None)
@given(st.lists(st.tuples(names, val), min_size=1, max_size=4), st.sampled_from(targets), st.booleans())
def t(headers, target, use_entra):
    m, p, q = target
    out = run(
        ent if use_entra else plain,
        m,
        p,
        headers,
        body=b'{"text":"hi","messages":[{"role":"user","content":"hi"}]}',
        query=q,
    )
    count[0] += 1
    if "exc" in out or out.get("status", 500) >= 500:
        bad.append((headers, target, use_entra, out.get("status"), out.get("exc")))
        raise AssertionError((headers, target, use_entra, out.get("status"), out.get("exc")))
    # accepted => must have presented a valid credential
    if out["status"] not in (401,):
        vals = b" ".join(v for _, v in headers)
        assert API_KEY.encode() in vals or ADMIN_KEY.encode() in vals or TOK in vals, (headers, target, out["status"])


try:
    t()
    print("hypothesis: OK,", count[0], "cases, no 5xx/exception, no accept without a real credential")
except Exception as e:
    print("FAILED", e)
# specific odd values
for h in (
    [(b"api-key", b"\xff\xfe")],
    [(b"api-key", "ключ".encode())],
    [(b"authorization", b"Bearer \xe2\x82\xac.\xe2\x82\xac.\xe2\x82\xac")],
    [(b"authorization", b"Bearer " + b"a." * 1 + b"b")],
    [(b"api-key", b""), (b"authorization", b"Bearer " + API_KEY.encode())],
    [(b"api-key", b"wrong"), (b"authorization", b"Bearer " + API_KEY.encode())],
    [(b"api-key", b"wrong"), (b"api-key", API_KEY.encode())],
    [(b"authorization", b"Bearer   " + API_KEY.encode() + b"   ")],
    [(b"authorization", b"bEaReR " + API_KEY.encode())],
    [(b"authorization", API_KEY.encode())],
    [(b"api-key", b" " + API_KEY.encode())],
    [(b"api-key", API_KEY.encode() + b" ")],
    [(b"api-key", API_KEY.upper().encode())],
    [(b"api-key", ADMIN_KEY.encode())],
    [(b"x-foundry-admin-key", ADMIN_KEY.encode())],
    [(b"api-key", API_KEY.encode()[:-1])],
    [(b"api-key", API_KEY.encode() + b"\xc2\xa0")],
):
    o = run(plain, "GET", "/openai/v1/models", h)
    print(h, "->", o.get("status"), o.get("exc", ""))
# keys containing non-latin-1 chars in config: can a client ever present them?
cfg = base_config()
cfg["auth"]["api_keys"] = ["ключ-€"]
app2 = client(cfg).app
for enc in ("utf-8",):
    o = run(app2, "GET", "/openai/v1/models", [(b"api-key", "ключ-€".encode(enc))])
    print("non-latin-1 configured key sent as utf-8 ->", o.get("status"))
