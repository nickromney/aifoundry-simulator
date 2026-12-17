"""The headers the service puts on a reply, held to the recordings.

``apim-request-id`` is on every recorded reply. ``x-ms-client-request-id`` is
on the model routes' replies to a caller the service recognised, but for a
project's Responses and ``/models`` embeddings. tests/test_live_surface_replies.py
holds the same for the 294 requests ``make replay`` sends; these are the rest.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from app.main import create_app
from scripts.live_replay import HEADERS_NOT_SIMULATED, REQUEST_IDS
from tests import conftest
from tests.conftest import ADMIN_HEADERS, ANALYZE_PATH, API_HEADERS, CHAT_PATH, EMBEDDINGS_PATH, chat, chat_body
from tests.test_entra_auth import Keypair, bearer
from tests.test_live_v1_replies import LIVE, ask, no_role_client

V1 = "/openai/v1"
PROJECT_V1 = "/api/projects/demo/openai/v1"
SERVICE, CLIENT = REQUEST_IDS
# Refusals of a credential or by a limit need a state of their own; one reply came through a project's endpoint.
ASKED = sorted(name for name, seen in LIVE.items() if seen["status"] not in (401, 429) and name != "project-responses")
FIXTURES = sorted((conftest.REPO_ROOT / "tests" / "fixtures").glob("live_*.json"))


def recorded() -> list[dict[str, Any]]:
    """Every recorded HTTP reply. The guardrails are Resource Manager's, which have no headers."""
    replies = [seen for path in FIXTURES for seen in json.loads(path.read_text()).values()]
    return [seen for seen in replies if isinstance(seen, dict) and "headers" in seen]


@pytest.mark.contract("DATA-PLANE-REQUEST-IDS")
def test_every_recorded_reply_had_a_request_id_and_the_fixtures_hold_no_real_one():
    replies = recorded()
    assert len(replies) == 358
    assert {seen["headers"][SERVICE] for seen in replies} == {"request-id"}
    assert {seen["headers"].get(CLIENT) for seen in replies} == {None, "Not-Set"}


@pytest.mark.contract("DATA-PLANE-REQUEST-IDS")
def test_every_data_plane_reply_has_its_own_request_id(client):
    sent = [
        chat(client),
        chat(client, stream=True),
        chat(client, "[simulate:violence=6]"),
        client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "hello"}),
        client.post(ANALYZE_PATH, headers=API_HEADERS, json={"text": "hello"}),
        client.post("/language/:analyze-text?api-version=2026-05-01", headers=API_HEADERS, json={}),
        client.get(f"{V1}/models", headers=API_HEADERS),
        client.get(f"{V1}/models"),
        client.get("/nowhere"),
        client.get("/api/projects/demo/nowhere"),
        client.delete(CHAT_PATH, headers=API_HEADERS),
    ]
    assert [answer.status_code for answer in sent] == [200, 200, 400, 200, 200, 400, 200, 401, 404, 404, 404]
    ids = [answer.headers[SERVICE] for answer in sent]
    assert [str(uuid.UUID(found)) for found in ids] == ids
    assert len(set(ids)) == len(ids)
    # The simulator's own routes are not the service's.
    for path in ("/", "/openapi.json", "/foundry/health", "/foundry/console/", "/foundry/nowhere"):
        assert SERVICE not in client.get(path, headers=ADMIN_HEADERS).headers, path


@pytest.mark.contract("DATA-PLANE-REQUEST-IDS")
def test_an_injected_fault_and_a_spent_limit_have_the_ids_too(make_client):
    config = conftest.base_config()
    config["deployments"][0]["requests_per_minute"] = 1
    client = make_client(config)
    rules = {"rules": [{"name": "down", "times": 1, "fault": {"type": "server_error"}}]}
    assert client.put("/foundry/management/faults", headers=ADMIN_HEADERS, json=rules).status_code == 200
    answers = [chat(client) for _ in range(4)]
    assert answers[0].status_code == 500 and answers[-1].status_code == 429
    for answer in answers:
        assert uuid.UUID(answer.headers[SERVICE]) and answer.headers[CLIENT] == "Not-Set"


@pytest.mark.contract("DATA-PLANE-REQUEST-IDS")
def test_the_client_request_id_is_on_the_routes_the_recordings_show(client):
    body = {"model": "gpt-demo", **chat_body("hello")}
    asked = {"model": "gpt-demo", "input": "hello"}
    vectors = {"model": "text-embedding-demo", "input": "hello"}
    unserved = CHAT_PATH.replace("2024-10-21", "2099-01-01")
    for path, sent, status, expected in (
        (CHAT_PATH, body, 200, "Not-Set"),
        (CHAT_PATH.replace("gpt-demo", "nobody"), body, 404, "Not-Set"),
        (unserved, body, 404, None),
        (EMBEDDINGS_PATH, vectors, 200, "Not-Set"),
        (f"{V1}/chat/completions", body, 200, "Not-Set"),
        (f"{V1}/embeddings", vectors, 200, "Not-Set"),
        (f"{V1}/responses", asked, 200, "Not-Set"),
        (f"{V1}/responses", {**asked, "input": 5}, 400, "Not-Set"),
        (f"{V1}/responses", {**asked, "model": "nobody"}, 404, "Not-Set"),
        (f"{PROJECT_V1}/chat/completions", body, 200, "Not-Set"),
        (f"{PROJECT_V1}/responses", asked, 200, None),
        (f"{PROJECT_V1}/responses", {**asked, "model": "nobody"}, 404, None),
        (f"{PROJECT_V1}/embeddings", vectors, 404, None),
        ("/models/chat/completions", body, 200, "Not-Set"),
        ("/models/chat/completions?api-version=2099-01-01", body, 404, None),
        ("/models/embeddings", vectors, 200, None),
        ("/models/embeddings", {**vectors, "model": "nobody"}, 404, "Not-Set"),
        (f"{PROJECT_V1}/conversations", {}, 200, None),
    ):
        answer = client.post(path, headers=API_HEADERS, json=sent)
        assert (answer.status_code, answer.headers.get(CLIENT)) == (status, expected), (path, sent)
    stored = client.post(f"{V1}/responses", headers=API_HEADERS, json=asked).json()["id"]
    for path in (f"{V1}/responses/{stored}", f"{V1}/responses/{stored}/input_items", f"{V1}/models"):
        assert CLIENT not in client.get(path, headers=API_HEADERS).headers, path


@pytest.mark.contract("DATA-PLANE-REQUEST-IDS")
def test_a_client_request_id_that_is_sent_comes_back(client):
    """Adapted: no recorded request sent one. ``Not-Set`` is what live says when there is none to repeat."""
    for sent, expected in (("my-request-7", "my-request-7"), ("", "Not-Set")):
        answer = client.post(CHAT_PATH, headers={**API_HEADERS, CLIENT: sent}, json=chat_body("hello"))
        assert answer.headers[CLIENT] == expected
        assert answer.headers[SERVICE] != sent


@pytest.mark.contract("DATA-PLANE-REQUEST-IDS")
@pytest.mark.parametrize("name", ASKED)
def test_the_recorded_header_names_are_on_the_simulators_reply(make_client, name):
    config = conftest.reasoning_config()
    for deployment in config["deployments"]:
        deployment.update(tokens_per_minute=10_000, model_version="1")
        if deployment["kind"] == "chat":
            deployment["requests_per_minute"] = 10
    client = make_client(config)
    ours, live = ask(client, name).headers, LIVE[name]["headers"]
    assert live.keys() - HEADERS_NOT_SIMULATED.keys() <= {header.lower() for header in ours}
    assert {header for header in REQUEST_IDS if header in ours} == {header for header in REQUEST_IDS if header in live}


@pytest.mark.contract("DATA-PLANE-REQUEST-IDS")
def test_only_a_caller_the_service_could_read_gets_the_client_request_id(make_client):
    keys = Keypair("kid-live")
    client = no_role_client(make_client, keys)
    body = {"model": "gpt-demo", **chat_body("hello")}

    def names(headers: dict[str, str], path: str = f"{V1}/chat/completions") -> set[str]:
        refused = client.post(path, headers=headers, json=body)
        assert refused.status_code == 401
        return {name for name in REQUEST_IDS if name in refused.headers}

    assert names({}) == LIVE["no-credential"]["headers"].keys() & set(REQUEST_IDS) == {SERVICE}
    assert names(bearer("not-a-token")) == {SERVICE}
    no_role = bearer(keys.token(oid="principal-id"))
    assert names(no_role) == LIVE["no-role"]["headers"].keys() & set(REQUEST_IDS) == {SERVICE, CLIENT}
    assert names(no_role, CHAT_PATH) == {SERVICE, CLIENT}
    assert names(no_role, f"{PROJECT_V1}/responses") == {SERVICE}


@pytest.mark.contract("RATE-LIMIT-SCOPE")
@pytest.mark.parametrize("example", ["foundry.json", "foundry.keyless.json"])
def test_the_shipped_example_sends_the_recorded_rate_headers(example, monkeypatch):
    """A client that reads them finds them without any set-up; the limits are too high to be met by accident."""
    monkeypatch.setenv("FOUNDRY_LATENCY_MS", "0")
    client = conftest.TestClient(create_app(conftest.REPO_ROOT / "examples" / example))
    for path, name, sent in (
        (f"{V1}/chat/completions", "chat", {"model": "gpt-demo", **chat_body("hello")}),
        (f"{V1}/responses", "responses", {"model": "gpt-demo", "input": "hello"}),
        (f"{V1}/embeddings", "embeddings", {"model": "text-embedding-demo", "input": "hello"}),
    ):
        live = {header for header in LIVE[name]["headers"] if header.startswith("x-ratelimit-")}
        answer = client.post(path, headers=API_HEADERS, json=sent)
        assert answer.status_code == 200
        assert {header for header in answer.headers if header.startswith("x-ratelimit-")} == live != set(), name
    assert {chat(client, str(number)).status_code for number in range(200)} == {200}
    # One deployment is left without a limit, for a load test.
    unlimited = client.post(CHAT_PATH.replace("gpt-demo", "gpt-nofilter"), headers=API_HEADERS, json=chat_body("hello"))
    assert not [header for header in unlimited.headers if header.startswith("x-ratelimit-")]
