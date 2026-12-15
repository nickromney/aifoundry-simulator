"""What the app answers where no handler decides: unknown paths and methods, HEAD, crashes, the route list.

FastAPI used to supply these; on Starlette app/main.py and app/routing.py
keep them as they were, and these tests hold them there.
"""

from __future__ import annotations

import re

from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from app.main import openapi_document, serve_openapi
from app.routes import content_safety_api, inference, language_api, management
from tests.conftest import ADMIN_HEADERS, API_HEADERS

JSON = "application/json"


def _api_routes(application) -> list[Route]:
    return [route for route in application.routes if isinstance(route, Route) and route.endpoint is not serve_openapi]


def test_an_unknown_path_is_a_json_404(client):
    for path in ("/foundry/nope", "/foundry/console/missing.js"):
        response = client.get(path, headers={**API_HEADERS, **ADMIN_HEADERS})
        assert response.status_code == 404, path
        assert response.headers["content-type"] == JSON, path
        assert response.content == b'{"detail":"Not Found"}', path


def test_an_unknown_path_outside_the_simulators_own_is_an_azure_404(client):
    for path in ("/nope", "/foundryx", "/openai/v1/nope", "/contentsafety/nope", "/aifoundry/openai/v1/models"):
        response = client.get(path, headers=API_HEADERS)
        assert response.status_code == 404, path
        assert response.json() == {"error": {"code": "404", "message": "Resource not found"}}, path
    for path in ("openai/v1/nope", "deployments", "openai/deployments/gpt-demo/chat/completions"):
        response = client.get(f"/api/projects/demo/{path}", headers=API_HEADERS)
        assert response.status_code == 404, path
        assert response.content == b"" and "content-type" not in response.headers, path


def test_a_wrong_method_on_an_azure_route_is_the_404_of_an_unknown_path(client):
    for method, path in (
        ("PUT", "/openai/v1/models"),
        ("GET", "/openai/v1/chat/completions"),
        ("DELETE", "/contentsafety/text:analyze"),
        ("PATCH", "/openai/v1/responses/resp_1"),
    ):
        response = client.request(method, path, headers=API_HEADERS)
        assert response.status_code == 404, (method, path)
        assert response.json() == {"error": {"code": "404", "message": "Resource not found"}}, (method, path)
    project = client.put("/api/projects/demo/openai/v1/models", headers=API_HEADERS)
    assert project.status_code == 404 and project.content == b""


def test_a_wrong_method_on_the_simulators_own_route_is_a_json_405_that_names_the_method_allowed(client):
    for method, path, allowed in (
        ("POST", "/foundry/health", "GET"),
        ("POST", "/", "GET"),
        # Several routes share the path: the first one registered names its method.
        ("POST", "/foundry/management/faults", "GET"),
        ("OPTIONS", "/foundry/health", "GET"),
    ):
        response = client.request(method, path, headers=API_HEADERS)
        assert response.status_code == 405, (method, path)
        assert response.headers["content-type"] == JSON, (method, path)
        assert response.headers["allow"] == allowed, (method, path)
        assert response.content == b'{"detail":"Method Not Allowed"}', (method, path)


def test_head_is_refused_on_the_api_and_answered_for_static_files_and_the_route_list(client):
    response = client.head("/foundry/health")
    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    assert all("HEAD" not in (route.methods or ()) for route in _api_routes(client.app))
    assert client.head("/openapi.json").status_code == 200
    assert client.head("/foundry/console/").status_code == 200


def test_a_trailing_slash_is_redirected_to_the_route_without_one(make_client):
    client = TestClient(make_client().app, follow_redirects=False)
    response = client.get("/foundry/health/")
    assert response.status_code == 307
    assert response.headers["location"] == "http://testserver/foundry/health"
    assert client.get("/foundry/console").headers["location"] == "http://testserver/foundry/console/"


def test_an_unhandled_error_is_a_plain_text_500(make_client, monkeypatch):
    def broken(request):
        raise RuntimeError("handler bug")

    monkeypatch.setattr(management, "_state", broken)
    client = TestClient(make_client().app, raise_server_exceptions=False)
    response = client.get("/foundry/startup")
    assert response.status_code == 500
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.text == "Internal Server Error"


def test_routes_are_matched_in_module_order_then_the_console_then_the_root(client):
    routes = client.app.routes
    assert isinstance(routes[0], Route) and routes[0].endpoint is serve_openapi
    tables = (
        inference.azure_router,
        inference.v1_router,
        inference.models_router,
        content_safety_api.router,
        language_api.router,
        management.router,
    )
    declared = [route for table in tables for route in table.routes]
    assert routes[1 : 1 + len(declared)] == declared
    console, root = routes[1 + len(declared) :]
    assert isinstance(console, Mount) and console.path == "/foundry/console"
    assert isinstance(root, Route) and root.path == "/" and root.methods == {"GET"}


def test_the_route_list_has_every_route_with_its_methods_and_path_parameters(client):
    schema = client.get("/openapi.json").json()
    assert schema == openapi_document(client.app)
    assert list(schema) == ["openapi", "info", "paths"]
    assert schema["openapi"] == "3.1.0"

    expected: dict[str, list[str]] = {}
    for route in _api_routes(client.app):
        expected.setdefault(route.path_format, []).extend(sorted(method.lower() for method in route.methods or ()))
    assert {path: list(operations) for path, operations in schema["paths"].items()} == expected
    assert list(schema["paths"]) == list(expected), "in the order the routes are matched"

    for path, operations in schema["paths"].items():
        names = re.findall(r"\{(\w+)\}", path)
        for operation in operations.values():
            assert sorted(operation) == (["parameters", "responses"] if names else ["responses"]), path
            assert operation.get("parameters", []) == [
                {"name": name, "in": "path", "required": True, "schema": {"type": "string"}} for name in names
            ], path
            assert list(operation["responses"]) == ["200"], path
    item = schema["paths"]["/foundry/management/blocklists/{blocklist_name}/items/{item_id}"]
    assert list(item) == ["get", "put", "delete"]
    assert "/openapi.json" not in schema["paths"]
