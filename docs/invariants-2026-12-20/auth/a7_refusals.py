from common import *
import itertools, inspect, re
from types import SimpleNamespace
from app import refusals as R, errors as E, model_rules as M, engine
from app.refusals import Endpoint, Operation, Publisher
from app.config import Deployment

VALUES = [
    None,
    True,
    False,
    0,
    1,
    -1,
    10**400,
    -(10**400),
    0.5,
    -0.0,
    1e308,
    5e-324,
    "",
    "x",
    "ü\U0001f600",
    "'\"\\\n",
    [],
    [1],
    {},
    {"a": [1]},
]
adm = SimpleNamespace(exceeded="tokens", retry_after_seconds=3, headers=lambda **k: {"x-ratelimit-limit-tokens": "1"})
fail = [SimpleNamespace(kind=k, code="401", message="m") for k in ("key", "token", "role")]
import json as J

makers = []
for v in VALUES:
    for p in Publisher:
        makers += [
            lambda v=v, p=p: R.unknown_field("f", v, publisher=p, reasons=True),
            lambda v=v, p=p: R.unknown_field("f", v, publisher=p, reasons=False),
            lambda v=v, p=p: R.messages_not_a_list(v, "m", p),
            lambda v=v, p=p: R.unknown_role(3, v, "m", p),
            lambda v=v, p=p: R.not_a_boolean("stream", v, "m", p),
        ]
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            makers += [
                lambda v=v, p=p: R.out_of_range("temperature", v, 0.0, 2.0, publisher=p),
                lambda v=v, p=p: R.out_of_range("top_p", v, -2.0, 1.0, publisher=p),
            ]
    makers += [
        lambda v=v: R.unsupported("messages.0.role", v),
        lambda v=v: R.invalid_service_tier(v, ("auto", "default")),
        lambda v=v: R.invalid_service_tier(v, ("auto",)),
        lambda v=v: R.invalid_service_tier(v, ()),
        lambda v=v: R.wrong_type("p", v, "boolean"),
        lambda v=v: R.wrong_strict("p", v),
        lambda v=v: R.wrong_input_type(v),
        lambda v=v: R.not_an_item("input.0", v),
        lambda v=v: R.not_an_object(v),
    ]
for p in Publisher:
    makers += [lambda p=p: R.no_messages("m", p)]
for s in ["x", "", "ü", "a'b", "messages.0.role", "tools.12.function", "a..b", ".", "0", "007", "x.٣", "x.²", "x.１"]:
    makers += [
        lambda s=s: R.invalid("m", s),
        lambda s=s: R.unsupported(s, 1),
        lambda s=s: R.invalid_value(s, ("a", "b", "c"), s),
        lambda s=s: R.no_response(s),
        lambda s=s: R.no_conversation_to_continue(s),
        lambda s=s: R.no_conversation("res", "proj", s),
        lambda s=s: R.no_conversation("res", "proj", s, items=True),
        lambda s=s: R.project_malformed_conversation(s),
        lambda s=s: R.wrong_operation(s),
        lambda s=s: R.project_invalid_payload(s, s),
        lambda s=s: R.azure_words(s, param=s, code=s),
        lambda s=s: R.own_words(s),
        lambda s=s: R.rate_limited(adm, s, s),
        lambda s=s: R.rate_limited(adm, s),
    ]
makers += [
    lambda: R.no_conversation("r", "p", "conv_" + "a" * 16),
    lambda: R.no_conversation("r", "p", "conv_" + "a" * 16 + "\n"),
    R.unknown_project_effort,
    R.not_served,
    R.no_project_embeddings,
    R.no_model,
    R.no_deployment,
    lambda: R.prompt_blocked({"hate": {"filtered": True}}),
    lambda: R.unreadable(ValueError("boom")),
    lambda: R.unreadable(J.JSONDecodeError("Expecting value", "x", 0)),
    lambda: R.unreadable(J.JSONDecodeError("m", "a\nb\nc", 4)),
]
makers += [lambda f=f: R.unauthorized(f) for f in fail]
n = 0
bad = []
statuses = {}
for mk in makers:
    try:
        ref = mk()
    except Exception as e:
        bad.append(("construct", inspect.getsource(mk).strip()[:90], repr(e)))
        continue
    for ep, op in itertools.product(Endpoint, [None, *Operation]):
        n += 1
        try:
            resp = ref.reply(ep, op)
            body = bytes(resp.body)
            if body:
                J.loads(body.decode("utf-8"))
            assert 400 <= resp.status_code < 500, resp.status_code
            statuses[resp.status_code] = statuses.get(resp.status_code, 0) + 1
            if body:
                d = J.loads(body)
                assert isinstance(d, dict)
                if resp.status_code == 401:
                    assert "error" in d or d.get("statusCode") == 401
        except Exception as e:
            bad.append(
                (ep.name, op and op.name, re.sub(r"\s+", " ", inspect.getsource(mk).strip())[:110], repr(e)[:120])
            )
print("refusal x endpoint x operation combos:", n, "status histogram:", statuses)
print("failures:", len(bad))
seen = set()
for b in bad:
    key = b[-2:] if len(b) == 4 else b
    if (b[-1][:40], b[-2][:40]) in seen:
        continue
    seen.add((b[-1][:40], b[-2][:40]))
    print("  ", b)

print("== model_rules table invariants")
for name, r in M.REASONING_MODELS.items():
    checks = {
        "default in chat_efforts": r.default_effort in r.chat_efforts,
        "default in responses_efforts": r.default_effort in r.responses_efforts,
        "chat efforts all known to engine": set(r.chat_efforts) <= set(engine.REASONING_TOKENS),
        "responses efforts all known": set(r.responses_efforts) <= set(engine.REASONING_TOKENS),
        "len>=2 (for _listed)": len(r.chat_efforts) >= 2 and len(r.responses_efforts) >= 2,
        "'none' present": "none" in r.chat_efforts and "none" in r.responses_efforts,
        "publisher is AZURE_OPENAI": M.publisher(SimpleNamespace(model=name)) is Publisher.AZURE_OPENAI,
        "no dup efforts": len(set(r.chat_efforts)) == len(r.chat_efforts),
    }
    print(" ", name, {k: v for k, v in checks.items() if not v} or "all hold")
print(
    "  engine.REASONING_TOKENS:",
    dict(engine.REASONING_TOKENS) if hasattr(engine.REASONING_TOKENS, "items") else engine.REASONING_TOKENS,
)
print("  VERSIONS keys disjoint from REASONING_MODELS:", not (set(M.VERSIONS) & set(M.REASONING_MODELS)))
for m in [
    "gpt-4o-mini",
    "GPT-4o",
    "chatgpt-4o",
    "o1",
    "o٣-mini",
    "ollama",
    "o1lama-3",
    "open-mistral",
    "codex-mini",
    "text-embedding-3-small",
    "Phi-4-mini-instruct",
    "phi4",
    "PHI-3",
    "phi",
    "phi-x",
    "Mistral-Large-3",
    "",
    "philosopher-7",
    "phi٣",
    "omni",
    "o",
    "xgpt-4",
    " gpt-4",
]:
    print(f"   publisher({m!r}) = {M.publisher(SimpleNamespace(model=m)).name}", end=";")
print()
print("== _listed / _plain edge cases")
for vals in ((), ("a",), ("a", "b")):
    try:
        print("  _listed", vals, "->", M._listed(vals))
    except Exception as e:
        print("  _listed", vals, "-> RAISES", type(e).__name__)
print("== api_version_unserved")
for v in [
    None,
    "",
    "2024-10-21",
    "2024-10-21-preview",
    "2024-10-21\n",
    "2024-99-99",
    "2024-1٠-21",
    "２０２４-10-21",
    "2024-10-2١-preview",
    "2026-12-20",
    "2026-12-21",
    "2099-01-01",
    "2023-03-15",
    "2023-03-14",
    "2024-10-21-PREVIEW",
    " 2024-10-21",
]:
    print(f"   {v!r}: unserved={E.api_version_unserved(v, '2023-03-15')}", end=";")
print()
