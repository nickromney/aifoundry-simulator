"""Keyless (Entra ID / managed identity) data-plane auth.

Keypairs are generated per test run; no key material is committed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from email.message import Message
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from starlette.testclient import TestClient

from app import auth, http_client
from app.auth import INVALID_TOKEN_MESSAGE
from app.config import ConfigError, load_config
from tests.conftest import (
    ADMIN_HEADERS,
    ANALYZE_PATH,
    API_KEY,
    CHAT_PATH,
    EMBEDDINGS_PATH,
    base_config,
    chat_body,
)

ISSUER = "http://apim-simulator:8000/.well-known/workload-identity"
JWKS_URI = f"{ISSUER}/jwks.json"
AUDIENCE = "https://cognitiveservices.azure.com"
LANGUAGE_PATH = "/language/:analyze-text?api-version=2026-05-01"


class Keypair:
    def __init__(self, kid: str) -> None:
        self.kid = kid
        self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public = self.private.public_key()

    def jwk(self) -> dict[str, Any]:
        entry = RSAAlgorithm.to_jwk(self.public, as_dict=True)
        return {**entry, "kid": self.kid, "use": "sig", "alg": "RS256"}

    def public_pem(self) -> bytes:
        return self.public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def token(self, *, headers: dict[str, Any] | None = None, **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "system-assigned",
            "oid": "system-assigned",
            "appid": "system-assigned",
            "tid": "00000000-0000-0000-0000-000000000000",
            "iat": now,
            "nbf": now,
            "exp": now + 600,
        }
        claims.update(overrides)
        claims = {key: value for key, value in claims.items() if value is not None}
        return jwt.encode(claims, self.private, algorithm="RS256", headers={"kid": self.kid, **(headers or {})})


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned(header: dict[str, Any], claims: dict[str, Any]) -> str:
    return f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"


@pytest.fixture(scope="module")
def keys() -> Keypair:
    return Keypair("kid-one")


class JwksServer:
    """Stands in for ``http_client.send`` and counts JWKS fetches."""

    def __init__(self, *keypairs: Keypair) -> None:
        self.keypairs = list(keypairs)
        self.requests = 0
        self.fail = False
        self.status = 200

    def __call__(self, method: str, url: str, *, timeout: float) -> http_client.HttpResponse:
        self.requests += 1
        assert (method, url) == ("GET", JWKS_URI)
        if self.fail:
            raise http_client.TransportError("connection refused")
        body = json.dumps({"keys": [pair.jwk() for pair in self.keypairs]}).encode()
        return http_client.HttpResponse(self.status, Message(), body)


class Clock:
    """Stands in for ``app.auth``'s ``time``: it moves only when a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(auth, "time", fake)
    return fake


def entra_config(
    *,
    roles: dict[str, list[str]] | None = None,
    issuer: dict[str, Any] | None = None,
    disable_local_auth: bool = False,
) -> dict[str, Any]:
    config = base_config()
    config["auth"]["disable_local_auth"] = disable_local_auth
    config["auth"]["entra"] = {
        "enabled": True,
        "trusted_issuers": [issuer or {"issuer": ISSUER, "jwks_uri": JWKS_URI}],
        "audiences": [AUDIENCE, "https://ai.azure.com"],
        "role_assignments": roles if roles is not None else {"system-assigned": ["Cognitive Services OpenAI User"]},
    }
    return config


@pytest.fixture
def entra_client(make_client, keys):
    def _make(server: JwksServer | None = None, **kwargs: Any):
        client = make_client(entra_config(**kwargs))
        client.app.state.foundry.jwks.send = server or JwksServer(keys)
        return client

    return _make


def bearer(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}", "content-type": "application/json"}


def assert_invalid_token(response: httpx.Response) -> None:
    assert response.status_code == 401
    assert response.json() == {"statusCode": 401, "message": INVALID_TOKEN_MESSAGE}


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_valid_token_with_role_is_accepted(entra_client, keys):
    client = entra_client()
    response = client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello"))
    assert response.status_code == 200
    embeddings = client.post(EMBEDDINGS_PATH, headers=bearer(keys.token()), json={"input": "hello"})
    assert embeddings.status_code == 200
    v1 = client.post(
        "/openai/v1/chat/completions", headers=bearer(keys.token()), json=chat_body("hi", model="gpt-demo")
    )
    assert v1.status_code == 200


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_principal_falls_back_to_sub(entra_client, keys):
    client = entra_client(roles={"app-sub": ["Azure AI User"]})
    token = keys.token(oid=None, sub="app-sub")
    assert client.post(CHAT_PATH, headers=bearer(token), json=chat_body("hello")).status_code == 200


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_foundry_user_is_the_renamed_azure_ai_user(entra_client, keys):
    client = entra_client(roles={"app-sub": ["Foundry User"]})
    token = keys.token(oid=None, sub="app-sub")
    assert client.post(CHAT_PATH, headers=bearer(token), json=chat_body("hello")).status_code == 200
    analyze = client.post(
        "/contentsafety/text:analyze?api-version=2024-09-01", headers=bearer(token), json={"text": "hello"}
    )
    assert analyze.status_code == 401


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_valid_token_without_role_is_permission_denied(entra_client, keys):
    client = entra_client(roles={"someone-else": ["Cognitive Services OpenAI User"]})
    response = client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello"))
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["code"] == "PermissionDenied"
    assert "x-ms-error-code" not in response.headers
    assert "`system-assigned`" in error["message"]
    assert "Microsoft.CognitiveServices/accounts/OpenAI/deployments/chat/completions/action" in error["message"]
    assert "POST /openai/deployments/gpt-demo/chat/completions" in error["message"]


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_roles_are_scoped_per_surface(entra_client, keys):
    openai_user = entra_client()
    denied = openai_user.post(ANALYZE_PATH, headers=bearer(keys.token()), json={"text": "hello"})
    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "PermissionDenied"
    language_denied = openai_user.post(LANGUAGE_PATH, headers=bearer(keys.token()), json={})
    assert language_denied.json()["error"]["code"] == "PermissionDenied"

    cognitive_user = entra_client(roles={"system-assigned": ["Cognitive Services User"]})
    assert cognitive_user.post(ANALYZE_PATH, headers=bearer(keys.token()), json={"text": "hello"}).status_code == 200
    assert cognitive_user.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")).status_code == 200


@pytest.mark.contract("AOAI-ENTRA-AUTH")
@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "https://management.azure.com"},
        {"iss": "http://evil.example/.well-known/workload-identity"},
        {"exp": int(time.time()) - 3600, "nbf": int(time.time()) - 7200, "iat": int(time.time()) - 7200},
        {"nbf": int(time.time()) + 3600},
        {"exp": None},
    ],
    ids=["wrong-aud", "wrong-iss", "expired", "not-yet-valid", "no-exp"],
)
def test_invalid_tokens_are_rejected(entra_client, keys, overrides):
    client = entra_client()
    response = client.post(CHAT_PATH, headers=bearer(keys.token(**overrides)), json=chat_body("hello"))
    assert_invalid_token(response)


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_small_clock_skew_is_tolerated(entra_client, keys):
    client = entra_client()
    token = keys.token(exp=int(time.time()) - 10)
    assert client.post(CHAT_PATH, headers=bearer(token), json=chat_body("hello")).status_code == 200


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_alg_none_is_rejected(entra_client, keys):
    client = entra_client()
    claims = jwt.decode(keys.token(), options={"verify_signature": False})
    token = _unsigned({"alg": "none", "typ": "JWT", "kid": keys.kid}, claims) + "."
    assert_invalid_token(client.post(CHAT_PATH, headers=bearer(token), json=chat_body("hello")))


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_hs256_signed_with_public_key_is_rejected(entra_client, keys):
    client = entra_client()
    claims = jwt.decode(keys.token(), options={"verify_signature": False})
    signing_input = _unsigned({"alg": "HS256", "typ": "JWT", "kid": keys.kid}, claims)
    signature = hmac.new(keys.public_pem(), signing_input.encode(), hashlib.sha256).digest()
    token = f"{signing_input}.{_b64(signature)}"
    assert_invalid_token(client.post(CHAT_PATH, headers=bearer(token), json=chat_body("hello")))


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_token_signed_by_untrusted_key_is_rejected(entra_client, keys):
    client = entra_client()
    impostor = Keypair(keys.kid)
    assert_invalid_token(client.post(CHAT_PATH, headers=bearer(impostor.token()), json=chat_body("hello")))


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_non_jwt_bearer_still_uses_key_path(entra_client):
    client = entra_client()
    assert client.post(CHAT_PATH, headers=bearer(API_KEY), json=chat_body("hello")).status_code == 200
    rejected = client.post(CHAT_PATH, headers=bearer("not-a-key"), json=chat_body("hello"))
    assert rejected.status_code == 401
    assert rejected.json()["error"]["code"] == "401"
    assert "invalid subscription key" in rejected.json()["error"]["message"]


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_jwt_bearer_is_a_key_when_entra_disabled(make_client, keys):
    client = make_client()
    response = client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello"))
    assert response.status_code == 401
    assert "invalid subscription key" in response.json()["error"]["message"]


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_tokens_never_reach_management_plane(entra_client, keys):
    client = entra_client(roles={"system-assigned": ["Cognitive Services OpenAI Contributor"]})
    assert client.get("/foundry/management/status", headers=bearer(keys.token())).status_code == 401
    assert client.get("/foundry/management/status", headers=ADMIN_HEADERS).status_code == 200


@pytest.mark.contract("AOAI-DISABLE-LOCAL-AUTH")
def test_disable_local_auth_blocks_keys_but_allows_tokens(entra_client, keys):
    client = entra_client(disable_local_auth=True, roles={"system-assigned": ["Cognitive Services User"]})
    for headers in (
        {"api-key": API_KEY},
        bearer(API_KEY),
    ):
        response = client.post(CHAT_PATH, headers=headers, json=chat_body("hello"))
        assert response.status_code == 401
        assert "invalid subscription key" in response.json()["error"]["message"]
    language = client.post(LANGUAGE_PATH, headers={"Ocp-Apim-Subscription-Key": API_KEY}, json={})
    assert language.status_code == 401
    safety = client.post(ANALYZE_PATH, headers={"api-key": API_KEY}, json={"text": "hello"})
    assert safety.status_code == 401
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")).status_code == 200


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_jwks_is_cached(entra_client, keys):
    server = JwksServer(keys)
    client = entra_client(server)
    for _ in range(3):
        assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")).status_code == 200
    assert server.requests == 1


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_unknown_kid_refetches_once_then_fails_closed(entra_client, keys, clock):
    server = JwksServer(keys)
    client = entra_client(server)
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")).status_code == 200
    assert server.requests == 1

    stranger = Keypair("kid-unknown")
    assert_invalid_token(client.post(CHAT_PATH, headers=bearer(stranger.token()), json=chat_body("hello")))
    assert server.requests == 2

    rotated = Keypair("kid-two")
    server.keypairs.append(rotated)
    clock.now += auth.UNKNOWN_KID_REFETCH_SECONDS
    assert client.post(CHAT_PATH, headers=bearer(rotated.token()), json=chat_body("hello")).status_code == 200
    assert server.requests == 3


@pytest.mark.contract("AOAI-ENTRA-AUTH")
@pytest.mark.parametrize("issuer_down", [False, True])
def test_made_up_kids_share_one_refetch_until_the_cooldown_ends(entra_client, keys, clock, issuer_down):
    server = JwksServer(keys)
    client = entra_client(server)
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")).status_code == 200
    assert server.requests == 1

    server.fail = issuer_down
    for number in range(20):
        made_up = bearer(keys.token(headers={"kid": f"made-up-{number}"}))
        assert_invalid_token(client.post(CHAT_PATH, headers=made_up, json=chat_body("hello")))
    assert server.requests == 2
    # A key already held still verifies, and costs no fetch.
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")).status_code == 200
    assert server.requests == 2

    clock.now += auth.UNKNOWN_KID_REFETCH_SECONDS
    assert_invalid_token(client.post(CHAT_PATH, headers=made_up, json=chat_body("hello")))
    assert server.requests == 3


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_jwks_network_error_fails_closed_with_401(entra_client, keys):
    server = JwksServer(keys)
    server.fail = True
    client = entra_client(server)
    assert_invalid_token(client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")))


@pytest.mark.contract("AOAI-ENTRA-AUTH")
@pytest.mark.parametrize("status", [302, 404, 503])
def test_jwks_answer_that_is_not_a_success_fails_closed_with_401(entra_client, keys, status):
    server = JwksServer(keys)
    server.status = status
    client = entra_client(server)
    assert_invalid_token(client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")))


@pytest.mark.contract("AOAI-ENTRA-AUTH")
def test_public_key_file_issuer_needs_no_network(entra_client, keys, tmp_path):
    key_file = tmp_path / "issuer.pub.pem"
    key_file.write_bytes(keys.public_pem())
    server = JwksServer(keys)
    server.fail = True
    client = entra_client(server, issuer={"issuer": ISSUER, "public_key_file": str(key_file)})
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hello")).status_code == 200
    assert server.requests == 0
    assert_invalid_token(client.post(CHAT_PATH, headers=bearer(Keypair("x").token()), json=chat_body("hello")))


def _write(tmp_path, document: dict[str, Any]):
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda c: c["auth"]["entra"]["trusted_issuers"][0].update(public_key_file="/etc/hosts"),
            "exactly one of jwks_uri or public_key_file",
        ),
        (
            lambda c: c["auth"]["entra"]["trusted_issuers"][0].pop("jwks_uri"),
            "exactly one of jwks_uri or public_key_file",
        ),
        (lambda c: c["auth"]["entra"].update(trusted_issuers=[]), "at least one issuer"),
        (lambda c: c["auth"]["entra"].update(audiences=[]), "at least one audience"),
        (lambda c: c["auth"]["entra"].update(role_assignments={"x": "Azure AI User"}), "role_assignments.x"),
        (
            lambda c: c["auth"]["entra"]["trusted_issuers"][0].update(jwks_uri="file:///etc/passwd"),
            "http(s) URL",
        ),
        (
            lambda c: c["auth"]["entra"]["trusted_issuers"].__setitem__(
                0, {"issuer": ISSUER, "public_key_file": "/nonexistent/key.pem"}
            ),
            "does not exist",
        ),
        (lambda c: c["auth"]["entra"].update(enabled=False) or c["auth"].update(disable_local_auth=True), "requires"),
        (lambda c: c["auth"].update(disable_local_auth="yes"), "disable_local_auth must be a boolean"),
    ],
)
def test_entra_config_validation(tmp_path, mutate, message):
    config = entra_config()
    mutate(config)
    with pytest.raises(ConfigError, match=re.escape(message)):
        load_config(_write(tmp_path, config))


def test_entra_defaults_off_and_keys_optional_when_enabled(tmp_path):
    assert load_config(_write(tmp_path, base_config())).auth.entra.enabled is False
    config = entra_config(disable_local_auth=True)
    config["auth"]["api_keys"] = []
    loaded = load_config(_write(tmp_path, config)).auth
    assert loaded.disable_local_auth is True
    assert loaded.entra.role_assignments == {"system-assigned": ("Cognitive Services OpenAI User",)}


def test_keyless_example_config_trusts_apim_issuer():
    """examples/foundry.keyless.json is what the apim-simulator pairing loads; catch drift."""
    repo_root = Path(__file__).resolve().parents[1]
    keyless = load_config(repo_root / "examples" / "foundry.keyless.json")
    baseline = load_config(repo_root / "examples" / "foundry.json")
    entra = keyless.auth.entra
    assert entra.enabled is True
    assert keyless.auth.disable_local_auth is False
    assert [(issuer.issuer, issuer.jwks_uri, issuer.public_key_file) for issuer in entra.trusted_issuers] == [
        (ISSUER, JWKS_URI, None)
    ]
    assert entra.audiences == (AUDIENCE, "https://ai.azure.com")
    assert entra.role_assignments == {"system-assigned": ("Cognitive Services User",)}
    assert keyless.auth.api_keys == baseline.auth.api_keys
    assert keyless.auth.admin_keys == baseline.auth.admin_keys
    assert keyless.deployments == baseline.deployments
    assert keyless.content_filters == baseline.content_filters
    assert keyless.blocklists == baseline.blocklists


def _serving(body: bytes):
    def send(method: str, url: str, *, timeout: float) -> http_client.HttpResponse:
        return http_client.HttpResponse(200, Message(), body)

    return send


def test_a_private_key_in_the_jwks_is_not_a_verification_key(entra_client, keys):
    # It was kept, and checking a signature with it raised: a 500 for every token of that kid.
    private = {**RSAAlgorithm.to_jwk(keys.private, as_dict=True), "kid": keys.kid, "use": "sig", "alg": "RS256"}
    application = entra_client().app
    application.state.foundry.jwks.send = _serving(json.dumps({"keys": [private]}).encode())
    client = TestClient(application, raise_server_exceptions=False)
    response = client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hi"))
    assert (response.status_code, response.json()) == (401, {"statusCode": 401, "message": INVALID_TOKEN_MESSAGE})


def test_a_jwks_nested_past_the_stack_fails_closed_with_401(entra_client, keys):
    application = entra_client().app
    application.state.foundry.jwks.send = _serving(b"[" * 300_000)
    client = TestClient(application, raise_server_exceptions=False)
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hi")).status_code == 401


def test_reset_reads_a_public_key_file_again(entra_client, keys, tmp_path):
    # The key was read once and kept for the life of the process, so a replaced file was trusted only after a restart.
    pem = tmp_path / "issuer.pem"
    pem.write_bytes(keys.public_pem())
    client = entra_client(issuer={"issuer": ISSUER, "public_key_file": str(pem)})
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hi")).status_code == 200
    replaced = Keypair("kid-two")
    pem.write_bytes(replaced.public_pem())
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hi")).status_code == 200
    assert client.post("/foundry/management/reset", headers=ADMIN_HEADERS).status_code == 200
    assert client.post(CHAT_PATH, headers=bearer(keys.token()), json=chat_body("hi")).status_code == 401
    assert client.post(CHAT_PATH, headers=bearer(replaced.token()), json=chat_body("hi")).status_code == 200
