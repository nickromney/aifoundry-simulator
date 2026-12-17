"""No JSON type in any request field may crash a handler.

Request bodies are client-controlled. A list or object where a string was
expected is unhashable, so a membership test against a set raises before any
validation message is built. Every route that takes a body is driven with
every JSON type in every field its handlers read. It must answer with one of
that route's own refusals (status and error code, REFUSALS) or a success, and
a wrong type in a field the route's target body sends must be refused unless
VALID_ANYWAY lists the value as one that field may legitimately take.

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
        "/api/projects/demo/openai/v1/conversations",
        API_HEADERS,
        {"metadata": {"k": "v"}, "items": [{"type": "message", "role": "user", "content": "hello"}]},
    ),
    ("POST", "/openai/v1/conversations/{conversation_id}"): (
        "/api/projects/demo/openai/v1/conversations/conv_none",
        API_HEADERS,
        {"metadata": {"k": "v"}},
    ),
    ("POST", "/openai/v1/conversations/{conversation_id}/items"): (
        "/api/projects/demo/openai/v1/conversations/conv_none/items",
        API_HEADERS,
        {"items": [{"type": "function_call_output", "call_id": "c", "output": "o"}]},
    ),
    ("POST", "/contentsafety/text:detectProtectedMaterial"): (
        f"/contentsafety/text:detectProtectedMaterial?{CS_VERSION}",
        API_HEADERS,
        {"text": "hello"},
    ),
    ("POST", "/models/chat/completions"): (
        "/models/chat/completions?api-version=2024-05-01-preview",
        API_HEADERS,
        {"model": "gpt-demo", **CHAT},
    ),
    ("POST", "/models/embeddings"): (
        "/models/embeddings?api-version=2024-05-01-preview",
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

# How each route refuses a body: (status, error code). A wrong type must be answered with one of these, or
# accepted. The harvested field names over-collect, so a name the handler never reads may be accepted.
REFUSALS: dict[tuple[str, str], set[tuple[int, str | None]]] = {
    ("POST", "/openai/deployments/{deployment_name}/chat/completions"): {
        (400, None),
        (400, "parameter_not_supported"),
        (400, "unknown_parameter"),
    },
    ("POST", "/openai/deployments/{deployment_name}/embeddings"): {(400, None), (400, "parameter_not_supported")},
    ("POST", "/openai/v1/chat/completions"): {
        (400, None),
        (400, "parameter_not_supported"),
        (400, "unknown_parameter"),
    },
    ("POST", "/openai/v1/embeddings"): {
        (400, None),
        (400, "parameter_not_supported"),
        (404, "DeploymentNotFound"),  # for a model that is not a string
    },
    ("POST", "/openai/v1/responses"): {
        (400, None),
        (400, "parameter_not_supported"),
        (400, "unknown_parameter"),
        (400, "invalid_type"),
        (400, "invalid_value"),
        (400, "decimal_below_min_value"),
        (400, "decimal_above_max_value"),
        (400, "missing_required_parameter"),
    },
    # Nothing is stored under the id, so the body is never read.
    ("POST", "/openai/v1/responses/{response_id}/cancel"): {(404, None)},
    ("POST", "/openai/v1/conversations"): {(400, None), (400, "parameter_not_supported")},
    ("POST", "/openai/v1/conversations/{conversation_id}"): {(400, None)},
    ("POST", "/openai/v1/conversations/{conversation_id}/items"): {(400, None), (400, "parameter_not_supported")},
    ("POST", "/contentsafety/text:detectProtectedMaterial"): {(400, "InvalidRequestBody")},
    ("POST", "/models/chat/completions"): {
        (422, "Invalid input"),
        (400, "unsupported_request_value"),
        (400, None),  # "Missed model deployment", for a model that is not a string
    },
    ("POST", "/models/embeddings"): {
        (400, "parameter_not_supported"),
        (404, "DeploymentNotFound"),
        (400, None),
    },
    ("POST", "/contentsafety/text:analyze"): {(400, "InvalidRequestBody")},
    ("POST", "/contentsafety/text:shieldPrompt"): {(400, "InvalidRequestBody")},
    ("PATCH", "/contentsafety/text/blocklists/{name}"): {(400, "InvalidRequestBody")},
    ("POST", "/contentsafety/text/blocklists/{name}:addOrUpdateBlocklistItems"): {(400, "InvalidRequestBody")},
    ("POST", "/contentsafety/text/blocklists/{name}:removeBlocklistItems"): {(400, "InvalidRequestBody")},
    ("POST", "/language/:analyze-text"): {(400, "InvalidRequest")},
    ("PUT", f"{M}/deployments/{{name}}"): {(422, "InvalidRequestBody"), (422, "InvalidReference")},
    ("PUT", f"{M}/content-filters/{{name}}"): {(422, "InvalidRequestBody")},
    ("PUT", f"{M}/blocklists/{{name}}"): {(422, "InvalidRequestBody")},
    ("PUT", f"{M}/faults"): {(422, "InvalidFaultRules")},
    ("PUT", f"{M}/blocklists/{{blocklist_name}}/items/{{item_id}}"): {(422, "InvalidRequestBody")},
}

# Values from WRONG that a field the target body sends may legitimately take: the field's own type, an empty
# value, or null for an optional field. Any other wrong value in such a field must be refused, not accepted.
# Keyed by route, then by the field (or ``field.key`` one level down).
VALID_ANYWAY: dict[tuple[str, str], dict[str, tuple[Any, ...]]] = {
    ("PATCH", "/contentsafety/text/blocklists/{name}"): {"description": ("",)},
    ("POST", "/contentsafety/text/blocklists/{name}:addOrUpdateBlocklistItems"): {
        "blocklistItems.description": ("",),
        "blocklistItems.isRegex": (True,),
    },
    ("POST", "/contentsafety/text/blocklists/{name}:removeBlocklistItems"): {"blocklistItemIds": ([],)},
    ("POST", "/contentsafety/text:shieldPrompt"): {"documents": ([],), "userPrompt": (None, "")},
    ("POST", "/language/:analyze-text"): {"parameters": ({},), "parameters.piiCategories": (None, [])},
    ("POST", "/models/chat/completions"): {"messages.content": ("",)},
    ("POST", "/openai/deployments/{deployment_name}/chat/completions"): {"messages.content": ("",)},
    ("POST", "/openai/v1/chat/completions"): {"messages.content": ("",)},
    # Empty text is embedded today; F3 in docs/FOUNDRY-REVIEW-2026-12-12.md may refuse it, which also passes.
    ("POST", "/openai/deployments/{deployment_name}/embeddings"): {"input": ("",)},
    ("POST", "/openai/v1/embeddings"): {"input": ("",)},
    ("POST", "/models/embeddings"): {
        "input": ("",),
        # A known gap, held by test_a_model_inference_model_that_is_not_a_string_is_refused: the one embeddings
        # deployment answers whatever ``model`` holds, where the chat route refuses a non-string.
        "model": tuple(WRONG),
    },
    ("POST", "/openai/v1/responses"): {"input": ("",)},
    ("POST", "/openai/v1/conversations"): {
        "items": (None, []),
        "metadata": (None, {}),
        "metadata.k": ("",),
        "items.content": ("",),
    },
    ("POST", "/openai/v1/conversations/{conversation_id}"): {"metadata": (None, {}), "metadata.k": ("",)},
    ("POST", "/openai/v1/conversations/{conversation_id}/items"): {"items": ([],), "items.output": ("",)},
    ("PUT", f"{M}/blocklists/{{blocklist_name}}/items/{{item_id}}"): {"is_regex": (True,)},
    ("PUT", f"{M}/blocklists/{{name}}"): {"description": ("",)},
    ("PUT", f"{M}/content-filters/{{name}}"): {"blocklists": ([],), "categories": ({},)},
    ("PUT", f"{M}/deployments/{{name}}"): {"semantic_cache": (None, {}), "semantic_cache.enabled": (True,)},
    ("PUT", f"{M}/faults"): {"rules": ([],), "seed": (None, -1), "rules.fault": (None,)},
}


def _error_code(response) -> str | None:
    """The code in any of the simulator's error envelopes: OpenAI's, Azure's or the management API's."""
    body = response.json()
    error = body.get("error", body) if isinstance(body, dict) else {}
    return error.get("code") if isinstance(error, dict) else None


def _same(value: Any, allowed: tuple[Any, ...]) -> bool:
    return any(type(value) is type(other) and value == other for other in allowed)


def _assert_refused_or_valid(route: tuple[str, str], field: str, value: Any, sent: bool, response) -> None:
    """A refusal in the route's own shape, or a success the field is allowed to give.

    ``sent`` says the field is one the target body sends, so it is certainly read: a wrong type there must be
    refused unless VALID_ANYWAY lists it. A harvested name the body does not send may just be ignored.
    """
    where = f"{route[0]} {route[1]} {field}={value!r}"
    if response.is_success:
        assert not sent or _same(value, VALID_ANYWAY.get(route, {}).get(field, ())), f"{where} was accepted"
        return
    outcome = (response.status_code, _error_code(response))
    assert outcome in REFUSALS[route], f"{where} -> {outcome} {response.text[:200]}"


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
            created = client.post("/api/projects/demo/openai/v1/conversations", headers=API_HEADERS, json={})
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
            _assert_refused_or_valid(route, field, value, field in valid, response)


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
                _assert_refused_or_valid(route, f"{field}.{key}", wrong, key in inner, response)


def test_every_route_says_how_it_refuses_a_body():
    assert REFUSALS.keys() == TARGETS.keys()
    assert VALID_ANYWAY.keys() <= TARGETS.keys()


def test_a_model_inference_model_that_is_not_a_string_is_refused(client):
    # A model may be left out where one deployment can answer, but a model that is sent must be a name.
    chat = client.post(
        "/models/chat/completions?api-version=2024-05-01-preview", headers=API_HEADERS, json={**CHAT, "model": True}
    )
    assert (chat.status_code, chat.json()["error"]["message"]) == (400, "Missed model deployment")
    body = {"input": "hello", "model": True}
    response = client.post("/models/embeddings?api-version=2024-05-01-preview", headers=API_HEADERS, json=body)
    assert (response.status_code, _error_code(response)) == (404, "DeploymentNotFound")
    # An empty name is still read as no model, as before: the one embeddings deployment answers.
    blank = client.post(
        "/models/embeddings?api-version=2024-05-01-preview", headers=API_HEADERS, json={"input": "hello", "model": ""}
    )
    assert blank.status_code == 200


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
