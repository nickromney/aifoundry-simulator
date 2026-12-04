"""No JSON type in any request field may crash a handler.

Request bodies are client-controlled. A list or object where a string was
expected is unhashable, so a membership test against a set raises before any
validation message is built. Every field of every inference body is driven
with every JSON type and must answer with a client error or a success.
"""

from __future__ import annotations

import pytest

from tests.conftest import ANALYZE_PATH, API_HEADERS, CHAT_PATH, EMBEDDINGS_PATH, SHIELD_PATH

WRONG = [None, True, 1.5, -1, 0, "x", "", [], {}, [[]], [{}], [None], {"a": []}, ["x", 1]]

SURFACES = {
    "azure-chat": (
        CHAT_PATH,
        {"messages": [{"role": "user", "content": "hello"}]},
        [
            "messages",
            "max_completion_tokens",
            "max_tokens",
            "model",
            "n",
            "presence_penalty",
            "frequency_penalty",
            "seed",
            "stop",
            "stream",
            "stream_options",
            "temperature",
            "top_p",
            "user",
            "tools",
            "response_format",
        ],
    ),
    "v1-chat": (
        "/openai/v1/chat/completions",
        {"model": "gpt-demo", "messages": [{"role": "user", "content": "hello"}]},
        ["messages", "model", "max_tokens", "stop", "stream", "stream_options", "n"],
    ),
    "inference-chat": (
        "/models/chat/completions?api-version=2025-04-01",
        {"model": "gpt-demo", "messages": [{"role": "user", "content": "hello"}]},
        ["messages", "model", "max_tokens", "stop", "stream", "temperature", "top_p", "seed"],
    ),
    "azure-embeddings": (
        EMBEDDINGS_PATH,
        {"input": "hello"},
        ["input", "dimensions", "encoding_format", "model", "user"],
    ),
    "inference-embeddings": (
        "/models/embeddings?api-version=2025-04-01",
        {"model": "text-embedding-demo", "input": "hello"},
        ["input", "dimensions", "encoding_format", "model"],
    ),
    "responses": (
        "/openai/v1/responses",
        {"model": "gpt-demo", "input": "hello"},
        ["input", "model", "instructions", "metadata", "max_output_tokens", "store", "stream", "tools", "background"],
    ),
    "analyze": (
        ANALYZE_PATH,
        {"text": "hello"},
        ["text", "categories", "blocklistNames", "haltOnBlocklistHit", "outputType"],
    ),
    "shield": (SHIELD_PATH, {"userPrompt": "hello"}, ["userPrompt", "documents"]),
    "language": (
        "/language/:analyze-text?api-version=2026-05-01",
        {
            "kind": "PiiEntityRecognition",
            "analysisInput": {"documents": [{"id": "1", "text": "hello"}]},
        },
        ["kind", "parameters", "analysisInput"],
    ),
}

CASES = [(surface, field) for surface, (_, _, fields) in SURFACES.items() for field in fields]


@pytest.mark.parametrize(("surface", "field"), CASES, ids=[f"{s}:{f}" for s, f in CASES])
def test_wrong_json_types_get_a_client_error(client, surface, field):
    path, body, _ = SURFACES[surface]
    for value in WRONG:
        response = client.post(path, headers=API_HEADERS, json={**body, field: value})
        assert response.status_code < 500, f"{field}={value!r} -> {response.status_code} {response.text[:200]}"


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("body", [None, True, 1, "x", []])
def test_a_body_that_is_not_an_object_gets_a_client_error(client, surface, body):
    response = client.post(SURFACES[surface][0], headers=API_HEADERS, json=body)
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
