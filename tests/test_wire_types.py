"""No JSON type in any request field may crash a handler.

Request bodies are client-controlled. A list or object where a string was
expected is unhashable, so a membership test against a set raises before any
validation message is built. Every route that takes a body is driven with
every JSON type in every field its handlers read, and must answer with a
client error or a success.

The routes come from the app, so a new one fails here until it has a target.
The field names are harvested from the handlers' source: string keys and the
members of tuple, list and set literals. That finds fields read by key, read
in a loop or refused by name; a field read some other way has to be added to
the route's target body.
"""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path
from typing import Any

import pytest

from app.management_resources import KINDS
from tests import conftest
from tests.conftest import ADMIN_HEADERS, ANALYZE_PATH, API_HEADERS, CHAT_PATH, CS_VERSION, EMBEDDINGS_PATH, SHIELD_PATH

# One of each JSON type, plus the shapes that break naive checks: negative, empty, unhashable inside a list.
WRONG = [None, True, -1, 1.5, "", [], {}, [{}]]
BODY_METHODS = {"POST", "PUT", "PATCH"}
M = "/foundry/management"
CHAT = {"messages": [{"role": "user", "content": "hello"}]}

# (method, route template) -> (URL, headers, a body the route accepts).
TARGETS: dict[tuple[str, str], tuple[str, dict[str, str], dict[str, Any]]] = {
    ("POST", "/openai/deployments/{deployment_name}/chat/completions"): (CHAT_PATH, API_HEADERS, CHAT),
    ("POST", "/openai/deployments/{deployment_name}/embeddings"): (EMBEDDINGS_PATH, API_HEADERS, {"input": "hello"}),
    ("POST", "/openai/v1/chat/completions"): (
        "/openai/v1/chat/completions",
        API_HEADERS,
        {"model": "gpt-demo", **CHAT},
    ),
    ("POST", "/openai/v1/embeddings"): (
        "/openai/v1/embeddings",
        API_HEADERS,
        {"model": "text-embedding-demo", "input": "hello"},
    ),
    ("POST", "/openai/v1/responses"): ("/openai/v1/responses", API_HEADERS, {"model": "gpt-demo", "input": "hello"}),
    ("POST", "/openai/v1/responses/{response_id}/cancel"): ("/openai/v1/responses/resp_none/cancel", API_HEADERS, {}),
    ("POST", "/openai/v1/conversations"): (
        "/openai/v1/conversations",
        API_HEADERS,
        {"metadata": {"k": "v"}, "items": [{"type": "message", "role": "user", "content": "hello"}]},
    ),
    ("POST", "/openai/v1/conversations/{conversation_id}"): (
        "/openai/v1/conversations/conv_none",
        API_HEADERS,
        {"metadata": {"k": "v"}},
    ),
    ("POST", "/openai/v1/conversations/{conversation_id}/items"): (
        "/openai/v1/conversations/conv_none/items",
        API_HEADERS,
        {"items": [{"type": "function_call_output", "call_id": "c", "output": "o"}]},
    ),
    ("POST", "/contentsafety/text:detectProtectedMaterial"): (
        f"/contentsafety/text:detectProtectedMaterial?{CS_VERSION}",
        API_HEADERS,
        {"text": "hello"},
    ),
    ("POST", "/models/chat/completions"): (
        "/models/chat/completions?api-version=2025-04-01",
        API_HEADERS,
        {"model": "gpt-demo", **CHAT},
    ),
    ("POST", "/models/embeddings"): (
        "/models/embeddings?api-version=2025-04-01",
        API_HEADERS,
        {"model": "text-embedding-demo", "input": "hello"},
    ),
    ("POST", "/contentsafety/text:analyze"): (ANALYZE_PATH, API_HEADERS, {"text": "hello"}),
    ("POST", "/contentsafety/text:shieldPrompt"): (
        SHIELD_PATH,
        API_HEADERS,
        {"userPrompt": "hello", "documents": ["a"]},
    ),
    ("PATCH", "/contentsafety/text/blocklists/{name}"): (
        f"/contentsafety/text/blocklists/fuzz-list?{CS_VERSION}",
        API_HEADERS,
        {"description": "d"},
    ),
    ("POST", "/contentsafety/text/blocklists/{name}:addOrUpdateBlocklistItems"): (
        f"/contentsafety/text/blocklists/demo-blocklist:addOrUpdateBlocklistItems?{CS_VERSION}",
        API_HEADERS,
        {"blocklistItems": [{"text": "term", "description": "d", "isRegex": False}]},
    ),
    ("POST", "/contentsafety/text/blocklists/{name}:removeBlocklistItems"): (
        f"/contentsafety/text/blocklists/demo-blocklist:removeBlocklistItems?{CS_VERSION}",
        API_HEADERS,
        {"blocklistItemIds": ["missing"]},
    ),
    ("POST", "/language/:analyze-text"): (
        "/language/:analyze-text?api-version=2026-05-01",
        API_HEADERS,
        {
            "kind": "PiiEntityRecognition",
            "parameters": {"piiCategories": ["Email"]},
            "analysisInput": {"documents": [{"id": "1", "text": "hello"}]},
        },
    ),
    ("PUT", f"{M}/deployments/{{name}}"): (
        f"{M}/deployments/fuzz",
        ADMIN_HEADERS,
        {"model": "m", "kind": "chat", "semantic_cache": {"enabled": True}},
    ),
    ("PUT", f"{M}/content-filters/{{name}}"): (
        f"{M}/content-filters/fuzz",
        ADMIN_HEADERS,
        {"categories": {"hate": "low"}, "blocklists": ["demo-blocklist"]},
    ),
    ("PUT", f"{M}/blocklists/{{name}}"): (f"{M}/blocklists/fuzz", ADMIN_HEADERS, {"description": "d"}),
    ("PUT", f"{M}/faults"): (
        f"{M}/faults",
        ADMIN_HEADERS,
        {"seed": 1, "rules": [{"name": "fuzz", "latency_ms": 1, "fault": {"type": "rate_limit"}}]},
    ),
    ("PUT", f"{M}/blocklists/{{blocklist_name}}/items/{{item_id}}"): (
        f"{M}/blocklists/demo-blocklist/items/fuzz",
        ADMIN_HEADERS,
        {"text": "term", "is_regex": False},
    ),
}

# Where each route module's handlers read body fields, besides the module itself.
ALSO_READ_IN = {
    "app.routes.inference": ["app.pipeline", "app.responses", "app.wire"],
    "app.routes.content_safety_api": [],
    "app.routes.language_api": ["app.pii"],
    "app.routes.management": ["app.management_resources", "app.config", "app.faults"],
}

# Routes with a body method that read no body at all, so there is nothing to fuzz.
BODYLESS = {("POST", f"{M}/reset")}


FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


def _string_keys(module_name: str) -> set[str]:
    """Strings a handler module could be using as body field names.

    Keys in ``x.get("k")``, ``x.pop("k")``, ``x["k"]`` and ``"k" in x``, and
    the members of tuple, list and set literals, which is how handlers loop
    over fields or list the ones they refuse. Paths and header names are
    dropped; the rest over-collects (response keys, enum values), which only
    costs requests.
    """
    source = Path(importlib.import_module(module_name).__file__ or "").read_text(encoding="utf-8")
    found: list[Any] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "pop"}:
            found += node.args[:1]
        elif isinstance(node, ast.Subscript):
            found.append(node.slice)
        elif isinstance(node, ast.Compare) and any(isinstance(op, ast.In | ast.NotIn) for op in node.ops):
            found.append(node.left)
        elif isinstance(node, ast.Tuple | ast.List | ast.Set):
            found += node.elts
    keys = {key.value for key in found if isinstance(key, ast.Constant) and isinstance(key.value, str)}
    return {key for key in keys if FIELD_NAME.fullmatch(key) and not key.lower().startswith(("x-", "content-"))}


def _body_routes() -> dict[tuple[str, str], str]:
    """(method, template) -> the module that defines the handler, for every route that takes a body."""
    application = conftest.create_app(conftest.EXAMPLE_CONFIG)
    return {
        (method, template): route.endpoint.__module__
        for route, template in conftest._api_routes(application.routes)
        for method in (route.methods or ())
        if method in BODY_METHODS and (method, template) not in BODYLESS
    }


ROUTES = _body_routes()
MANAGED_FIELDS = {field for kind in KINDS for field in kind.fields}


def _fields(route: tuple[str, str]) -> list[str]:
    module = ROUTES[route]
    keys = set(TARGETS[route][2]) | _string_keys(module)
    for extra in ALSO_READ_IN[module]:
        keys |= _string_keys(extra)
    if module == "app.routes.management":
        keys |= MANAGED_FIELDS
    return sorted(keys)


def _send(client, route: tuple[str, str], body: Any):
    url, headers, _ = TARGETS[route]
    if "conv_none" in url:
        # Conversation ids are made by the server, so each client makes one to aim at.
        if not hasattr(client, "fuzz_conversation"):
            created = client.post("/openai/v1/conversations", headers=API_HEADERS, json={})
            client.fuzz_conversation = created.json()["id"]
        url = url.replace("conv_none", client.fuzz_conversation)
    return client.request(route[0], url, headers=headers, json=body)


def test_every_route_that_takes_a_body_is_fuzzed():
    assert set(ROUTES) == set(TARGETS), "add a target for each new body-taking route, and drop removed ones"
    assert set(ROUTES.values()) == set(ALSO_READ_IN), "say where a new route module's handlers read body fields"
    assert len(ROUTES) >= 19
    assert BODYLESS <= conftest.served_routes(conftest.create_app(conftest.EXAMPLE_CONFIG))
    # The harvest must see fields nobody listed by hand: read by key, read in a loop, and refused by name.
    chat = set(_fields(("POST", "/openai/v1/chat/completions")))
    assert {"stream_options", "max_completion_tokens", "presence_penalty", "frequency_penalty", "tools"} <= chat
    assert "truncation" in _fields(("POST", "/openai/v1/responses"))
    assert "input_type" in _fields(("POST", "/models/embeddings"))
    assert not [name for name in chat if "/" in name or name.startswith("x-")]


@pytest.mark.parametrize("route", sorted(TARGETS), ids=lambda route: f"{route[0]} {route[1]}")
def test_wrong_json_types_get_a_client_error(client, route):
    valid = TARGETS[route][2]
    for field in _fields(route):
        for value in WRONG:
            response = _send(client, route, {**valid, field: value})
            assert response.status_code < 500, f"{field}={value!r} -> {response.status_code} {response.text[:200]}"


@pytest.mark.parametrize("route", sorted(TARGETS), ids=lambda route: f"{route[0]} {route[1]}")
def test_wrong_json_types_one_level_down_get_a_client_error(client, route):
    """Each key inside an object field, or inside the first object of a list field."""
    valid = TARGETS[route][2]
    inner_keys = sorted(set(_fields(route)) | {"id", "text", "type", "role", "content"})
    for field, value in valid.items():
        inner = value[0] if isinstance(value, list) and value and isinstance(value[0], dict) else value
        if not isinstance(inner, dict):
            continue
        for key in inner_keys:
            for wrong in WRONG:
                changed = {**inner, key: wrong}
                body = {**valid, field: [changed] if isinstance(value, list) else changed}
                response = _send(client, route, body)
                assert response.status_code < 500, f"{field}.{key}={wrong!r} -> {response.status_code}"


@pytest.mark.parametrize("route", sorted(TARGETS), ids=lambda route: f"{route[0]} {route[1]}")
@pytest.mark.parametrize("body", [None, True, 1, "x", []])
def test_a_body_that_is_not_an_object_gets_a_client_error(client, route, body):
    response = _send(client, route, body)
    assert 400 <= response.status_code < 500, response.text[:200]


@pytest.mark.parametrize("nested", WRONG)
def test_wrong_types_inside_messages_and_documents(client, nested):
    for content in (nested, [{"type": "text", "text": nested}], [{"type": nested}]):
        response = client.post(
            CHAT_PATH, headers=API_HEADERS, json={"messages": [{"role": "user", "content": content}]}
        )
        assert response.status_code < 500
    response = client.post(
        "/language/:analyze-text?api-version=2026-05-01",
        headers=API_HEADERS,
        json={
            "kind": "PiiEntityRecognition",
            "parameters": {"piiCategories": nested, "redactionPolicies": nested},
            "analysisInput": {"documents": [{"id": nested, "text": nested}]},
        },
    )
    assert response.status_code < 500
    response = client.post(SHIELD_PATH, headers=API_HEADERS, json={"userPrompt": "x", "documents": [nested]})
    assert response.status_code < 500


@pytest.mark.parametrize("route", sorted(TARGETS), ids=lambda route: f"{route[0]} {route[1]}")
def test_the_unfuzzed_body_is_accepted(client, route):
    """Otherwise every fuzzed request would stop at the same early rejection."""
    if route in conftest.ERROR_ONLY_ROUTES:
        return
    response = _send(client, route, TARGETS[route][2])
    assert response.status_code < 300, response.text[:200]
