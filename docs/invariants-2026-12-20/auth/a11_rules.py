from common import *
from types import SimpleNamespace
from hypothesis import given, settings, strategies as st, HealthCheck
from app import model_rules as M, refusals as R
from app.refusals import Endpoint, Operation

leaf = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-3, 3),
    st.integers(10**300, 10**301),
    st.floats(allow_nan=False, allow_infinity=False),
    st.sampled_from(["none", "low", "medium", "high", "xhigh", "max", "minimal", "", "x"]),
    st.text(max_size=5),
)
js = st.recursive(
    leaf,
    lambda c: st.one_of(
        st.lists(c, max_size=3), st.dictionaries(st.sampled_from(["effort", "a", "summary"]), c, max_size=3)
    ),
    max_leaves=6,
)
body = st.dictionaries(
    st.sampled_from(["temperature", "top_p", "reasoning", "reasoning_effort", "max_tokens", "max_completion_tokens"]),
    js,
    max_size=6,
)
models = st.sampled_from(["gpt-6.1-terra", "gpt-5.6-luna", "gpt-4o-mini", "Mistral-Large-3", "Phi-4-mini-instruct", ""])
n = [0]


@settings(max_examples=20000, deadline=None, suppress_health_check=list(HealthCheck), database=None)
@given(models, body, st.booleans(), st.sampled_from([None, "2026-01-01"]))
def t(model, b, tools, ver):
    d = SimpleNamespace(model=model, model_version=ver, name="d")
    n[0] += 1
    for check in (lambda: M.check_responses(d, b), lambda: M.check_chat(d, b, tools=tools)):
        try:
            check()
        except R.Refusal as ref:
            for ep in Endpoint:
                for op in (Operation.CHAT, Operation.RESPONSES):
                    resp = ref.reply(ep, op)
                    assert resp.status_code == 400
                    json.loads(bytes(resp.body))
    M.served_model(d)
    M.publisher(d)
    for budget in (None, 0, 1, 4, 5, 8, 9, 10**400):
        for tc in (True, False):
            for fmt in (None, "json_schema", "text"):
                assert isinstance(M.budget_too_small(d, budget, tool_call=tc, formatted=fmt), bool)


t()
print(
    "model_rules.check_chat/check_responses on arbitrary JSON values for the 6 fields they read:",
    n[0],
    "cases, only Refusal(400) or return; no other exception",
)
# apim-request-id on a 500
import logging

logging.disable(logging.CRITICAL)
from email.message import Message
from app import http_client
from jwt.algorithms import RSAAlgorithm

keys = Keypair("kid-one")
priv = json.loads(RSAAlgorithm.to_jwk(keys.private))
c = client(entra_config())
c.app.state.foundry.jwks.send = lambda m, u, *, timeout: http_client.HttpResponse(
    200, Message(), json.dumps({"keys": [{**priv, "kid": "kid-one"}]}).encode()
)
r = c.get("/openai/v1/models", headers={"authorization": f"Bearer {keys.token()}"})
print("500 reply:", r.status_code, repr(r.text), "apim-request-id present:", "apim-request-id" in r.headers)
# forged token (attacker key, same kid) also triggers it
forged = Keypair("kid-one").token()
r = c.get("/openai/v1/models", headers={"authorization": f"Bearer {forged}"})
print("forged-signature token against private-JWK JWKS:", r.status_code)
