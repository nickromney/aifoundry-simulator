from __future__ import annotations

import json

import pytest

from tests.conftest import (
    ADMIN_HEADERS,
    ANALYZE_PATH,
    API_HEADERS,
    API_KEY,
    METHODS,
    SHIELD_PATH,
    _api_routes,
    base_config,
    chat_body,
)


@pytest.mark.contract("FDY-HEALTH")
def test_health(client):
    response = client.get("/foundry/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.contract("FDY-STARTUP")
def test_startup(client):
    response = client.get("/foundry/startup")
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["resource"] == "test-foundry"
    assert payload["deployments"] == 3


@pytest.mark.contract("FDY-ROOT-HINT")
def test_root_hint_lists_entrypoints(client):
    payload = client.get("/").json()
    assert payload["service"] == "aifoundry-simulator"
    entrypoints = payload["entrypoints"]
    assert "azure_openai_chat" in entrypoints
    assert "content_safety_analyze" in entrypoints
    assert entrypoints["language_pii"] == "/language/:analyze-text?api-version=2026-05-01"


@pytest.mark.contract("FDY-OPENAPI")
def test_openapi_schema_lists_the_served_routes(client):
    """The simulator's own route list: generated, unauthenticated, and without the interactive docs."""
    response = client.get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema["openapi"].startswith("3.")
    assert schema["info"] == {"title": "Azure AI Foundry Simulator", "version": "0.1.0"}

    listed = {
        (method.upper(), path)
        for path, operations in schema["paths"].items()
        for method in operations
        if method.upper() in METHODS
    }
    served = {
        (method, template)
        for route, template in _api_routes(client.app.routes)
        for method in route.methods or ()
        if method in METHODS
    }
    assert listed == served, "every route is listed, and nothing is listed that is not served"
    chat = schema["paths"]["/openai/deployments/{deployment_name}/chat/completions"]["post"]
    assert [parameter["name"] for parameter in chat["parameters"]] == ["deployment_name"]
    assert "requestBody" not in chat, "bodies are validated by the handlers, so the schema does not describe them"

    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404


@pytest.mark.contract("MGMT-AUTH")
def test_management_requires_admin_key(client):
    assert client.get("/foundry/management/status").status_code == 401
    assert client.get("/foundry/management/status", headers={"X-Foundry-Admin-Key": "wrong"}).status_code == 401
    assert client.get("/foundry/management/status", headers=ADMIN_HEADERS).status_code == 200


@pytest.mark.contract("MGMT-AUTH")
def test_management_open_without_admin_keys(make_client):
    document = base_config()
    document["auth"].pop("admin_keys")
    client = make_client(document)
    assert client.get("/foundry/management/status").status_code == 200


@pytest.mark.contract("MGMT-STATUS")
def test_status_summary(client):
    payload = client.get("/foundry/management/status", headers=ADMIN_HEADERS).json()
    assert payload["resource"] == "test-foundry"
    assert payload["deployments"] == 3
    assert "default" in payload["content_filters"]
    assert "demo-blocklist" in payload["blocklists"]
    assert payload["semantic_cache_defaults"]["embeddings_deployment"] == "text-embedding-demo"


@pytest.mark.contract("MGMT-DEPLOYMENTS")
def test_deployments_listing(client):
    payload = client.get("/foundry/management/deployments", headers=ADMIN_HEADERS).json()
    by_name = {item["name"]: item for item in payload["deployments"]}
    assert by_name["gpt-demo"]["semantic_cache"]["enabled"] is True
    assert by_name["gpt-nofilter"]["semantic_cache"]["enabled"] is False
    assert by_name["gpt-nofilter"]["content_filter"] is None
    assert by_name["text-embedding-demo"]["kind"] == "embeddings"
    assert by_name["text-embedding-demo"]["dimensions"] == 256


# Zero deployments: every surface is probed and its behaviour pinned.

DATA_VERSION = "api-version=2024-10-21"
M = "/foundry/management"


def _zero_deployment_config() -> dict:
    document = base_config()
    document["deployments"] = []
    document["semantic_cache"] = {"enabled": False}
    return document


@pytest.mark.contract("MGMT-PER-REQUEST-CHECKS")
def test_names_inside_requests_are_checked_per_request_not_at_load(client):
    """What no config or management validation can catch: a name that arrives in a request."""
    unknown_blocklist = client.post(ANALYZE_PATH, json={"text": "hi", "blocklistNames": ["nope"]}, headers=API_HEADERS)
    assert unknown_blocklist.status_code == 404

    unknown_deployment = client.post(
        f"/openai/deployments/nope/chat/completions?{DATA_VERSION}", json=chat_body("hi"), headers=API_HEADERS
    )
    assert (unknown_deployment.status_code, unknown_deployment.json()["error"]["code"]) == (404, "DeploymentNotFound")

    wrong_kind = client.post(
        f"/openai/deployments/text-embedding-demo/chat/completions?{DATA_VERSION}",
        json=chat_body("hi"),
        headers=API_HEADERS,
    )
    assert wrong_kind.status_code == 400

    for path, body in (
        ("/openai/v1/chat/completions", chat_body("hi", model="nope")),
        ("/openai/v1/responses", {"input": "hi", "model": "nope"}),
        ("/models/chat/completions?api-version=2024-05-01-preview", chat_body("hi", model="nope")),
    ):
        assert client.post(path, json=body, headers=API_HEADERS).status_code == 404, path
    assert (
        client.post(
            "/openai/v1/chat/completions", json=chat_body("hi", model="text-embedding-demo"), headers=API_HEADERS
        )
    ).status_code == 400
    assert client.get("/openai/v1/models/nope", headers=API_HEADERS).status_code == 404


@pytest.mark.contract("MGMT-PER-REQUEST-CHECKS")
def test_a_deleted_deployment_stops_serving_and_an_unused_blocklist_can_go(client):
    assert client.put(f"{M}/deployments/tmp", json={"model": "m"}, headers=ADMIN_HEADERS).status_code == 201
    assert client.delete(f"{M}/deployments/tmp", headers=ADMIN_HEADERS).status_code == 204
    gone = client.post(
        f"/openai/deployments/tmp/chat/completions?{DATA_VERSION}", json=chat_body("hi"), headers=API_HEADERS
    )
    assert gone.status_code == 404

    replaced = client.put(f"{M}/content-filters/default", json={"blocklists": []}, headers=ADMIN_HEADERS)
    assert replaced.status_code == 200
    assert client.delete(f"{M}/blocklists/demo-blocklist", headers=ADMIN_HEADERS).status_code == 204
    dangling = client.put(f"{M}/content-filters/x", json={"blocklists": ["demo-blocklist"]}, headers=ADMIN_HEADERS)
    assert dangling.status_code == 422


@pytest.mark.contract("MGMT-ZERO-DEPLOYMENTS")
def test_zero_deployments_every_surface(make_client):
    client = make_client(_zero_deployment_config())
    assert client.get("/foundry/health").json()["status"] == "ok"
    startup = client.get("/foundry/startup").json()
    assert (startup["status"], startup["deployments"]) == ("ready", 0)
    assert client.get("/").status_code == 200

    status = client.get(f"{M}/status", headers=ADMIN_HEADERS).json()
    assert status["deployments"] == 0
    assert client.get(f"{M}/deployments", headers=ADMIN_HEADERS).json() == {"deployments": []}

    models = client.get("/openai/v1/models", headers=API_HEADERS)
    assert models.status_code == 200
    assert models.json() == {"object": "list", "data": []}
    assert client.get("/openai/v1/models/gpt-demo", headers=API_HEADERS).status_code == 404

    chat = client.post(
        f"/openai/deployments/gpt-demo/chat/completions?{DATA_VERSION}", json=chat_body("hi"), headers=API_HEADERS
    )
    assert chat.status_code == 404
    assert chat.json()["error"]["code"] == "DeploymentNotFound"
    embed = client.post(
        f"/openai/deployments/text-embedding-demo/embeddings?{DATA_VERSION}",
        json={"input": "hi"},
        headers=API_HEADERS,
    )
    assert embed.status_code == 404
    assert embed.json()["error"]["code"] == "DeploymentNotFound"

    assert client.post(ANALYZE_PATH, json={"text": "hello"}, headers=API_HEADERS).status_code == 200
    shield = client.post(SHIELD_PATH, json={"userPrompt": "hello", "documents": []}, headers=API_HEADERS)
    assert shield.status_code == 200
    pii = client.post(
        "/language/:analyze-text?api-version=2026-05-01",
        json={
            "kind": "PiiEntityRecognition",
            "analysisInput": {"documents": [{"id": "1", "language": "en", "text": "hi"}]},
        },
        headers={"Ocp-Apim-Subscription-Key": API_KEY, "content-type": "application/json"},
    )
    assert pii.status_code == 200


@pytest.mark.contract("MGMT-ZERO-DEPLOYMENTS")
def test_zero_deployments_modelless_requests_are_client_errors(make_client):
    client = make_client(_zero_deployment_config())
    for path, body in (
        ("/openai/v1/chat/completions", chat_body("hi")),
        ("/openai/v1/embeddings", {"input": "hi"}),
        ("/openai/v1/responses", {"input": "hi"}),
        ("/models/chat/completions?api-version=2024-05-01-preview", chat_body("hi")),
        ("/models/embeddings?api-version=2024-05-01-preview", {"input": "hi"}),
    ):
        response = client.post(path, json=body, headers=API_HEADERS)
        assert 400 <= response.status_code < 500, (path, response.status_code, response.text)


@pytest.mark.contract("MGMT-ZERO-DEPLOYMENTS")
def test_cli_inspect_with_zero_deployments(tmp_path, monkeypatch):
    import io
    from contextlib import redirect_stdout

    from starlette.testclient import TestClient

    import app.cli as cli
    from app.main import create_app

    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(_zero_deployment_config()), encoding="utf-8")
    application = create_app(path)
    monkeypatch.setattr(cli, "_client", lambda args: TestClient(application))
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = cli.main(["inspect"])
    assert code == 0
    payload = json.loads(buffer.getvalue())
    assert payload["complete"] is True
    assert payload["observations"]["deployments"]["body"] == {"deployments": []}


@pytest.mark.contract("MGMT-ZERO-DEPLOYMENTS")
def test_zero_to_one_to_two_to_zero_equals_the_empty_config(make_client):
    empty = make_client(_zero_deployment_config())
    client = make_client(_zero_deployment_config())

    def snapshot(c):
        status = c.get(f"{M}/status", headers=ADMIN_HEADERS).json()
        return {
            "status": status,
            "deployments": c.get(f"{M}/deployments", headers=ADMIN_HEADERS).json(),
            "startup": c.get("/foundry/startup").json()["deployments"],
            "models": c.get("/openai/v1/models", headers=API_HEADERS).json(),
        }

    assert client.put(f"{M}/deployments/a", json={"model": "m"}, headers=ADMIN_HEADERS).status_code == 201
    assert snapshot(client)["startup"] == 1
    embeddings = {"model": "e", "kind": "embeddings"}
    assert client.put(f"{M}/deployments/b", json=embeddings, headers=ADMIN_HEADERS).status_code == 201
    assert snapshot(client)["startup"] == 2
    assert client.delete(f"{M}/deployments/a", headers=ADMIN_HEADERS).status_code == 204
    assert client.delete(f"{M}/deployments/b", headers=ADMIN_HEADERS).status_code == 204
    assert snapshot(client) == snapshot(empty)
