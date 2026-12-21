from __future__ import annotations

import json
import time

import pytest

from app.faults import FaultError, FaultRules, parse_rule_set
from tests.conftest import ADMIN_HEADERS, API_HEADERS, CHAT_PATH, EMBEDDINGS_PATH, base_config, chat, chat_body

FAULTS = "/foundry/management/faults"
RESET = "/foundry/management/reset"


def put_rules(client, *rules, seed=None):
    return client.put(FAULTS, headers=ADMIN_HEADERS, json={"seed": seed, "rules": list(rules)})


# --- Fault rules ------------------------------------------------------------


@pytest.mark.contract("MGMT-FAULT-RULES")
def test_fault_rules_round_trip(client):
    assert client.get(FAULTS, headers=ADMIN_HEADERS).json() == {"seed": None, "rules": []}

    written = put_rules(
        client,
        {"name": "throttle", "deployment": "gpt-demo", "fault": {"type": "rate_limit", "retry_after_seconds": 7}},
        {"name": "slow", "latency_ms": 5},
        seed=42,
    )
    assert written.status_code == 200
    expected = {
        "seed": 42,
        "rules": [
            {
                "name": "throttle",
                "deployment": "gpt-demo",
                "probability": 1.0,
                "times": None,
                "latency_ms": 0,
                "fault": {"type": "rate_limit", "retry_after_seconds": 7},
                "fired": 0,
            },
            {
                "name": "slow",
                "deployment": None,
                "probability": 1.0,
                "times": None,
                "latency_ms": 5,
                "fault": None,
                "fired": 0,
            },
        ],
    }
    assert written.json() == expected
    assert client.get(FAULTS, headers=ADMIN_HEADERS).json() == expected

    cleared = client.delete(FAULTS, headers=ADMIN_HEADERS)
    assert cleared.status_code == 200
    assert cleared.json() == {"cleared": True, "cleared_rules": 2}
    assert client.get(FAULTS, headers=ADMIN_HEADERS).json()["rules"] == []


@pytest.mark.contract("MGMT-FAULT-RULES")
def test_fault_rules_need_admin_key(client):
    assert client.get(FAULTS).status_code == 401
    assert client.put(FAULTS, json={"rules": []}).status_code == 401
    assert client.delete(FAULTS).status_code == 401
    assert client.post(RESET).status_code == 401


@pytest.mark.contract("MGMT-FAULT-RULES")
@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ([], "the body must be an object"),
        ({"rules": "no"}, "rules must be an array"),
        ({"rules": [], "extra": 1}, "unknown field(s) extra"),
        ({"rules": [], "seed": "x"}, "seed must be an integer"),
        ({"rules": [{"latency_ms": 1}]}, "rules[0].name is required"),
        ({"rules": [{"name": "a"}]}, "needs latency_ms, fault, or both"),
        ({"rules": [{"name": "a", "latency_ms": -1}]}, "latency_ms must be an integer"),
        ({"rules": [{"name": "a", "latency_ms": True}]}, "latency_ms must be an integer"),
        ({"rules": [{"name": "a", "latency_ms": 1, "probability": 1.5}]}, "probability must be a number"),
        ({"rules": [{"name": "a", "latency_ms": 1, "times": 0}]}, "times must be a positive integer"),
        ({"rules": [{"name": "a", "latency_ms": 1, "deployment": ""}]}, "deployment must be a deployment name"),
        ({"rules": [{"name": "a", "latency_ms": 1, "colour": "red"}]}, "unknown field(s) colour"),
        ({"rules": [{"name": "a", "fault": "boom"}]}, "fault must be an object"),
        ({"rules": [{"name": "a", "fault": {"type": "explode"}}]}, "fault.type must be one of"),
        ({"rules": [{"name": "a", "fault": {"type": "rate_limit", "status": 429}}]}, "unknown field(s) status"),
        (
            {"rules": [{"name": "a", "fault": {"type": "server_error", "retry_after_seconds": 1}}]},
            "applies only to rate_limit",
        ),
        (
            {"rules": [{"name": "a", "fault": {"type": "rate_limit", "retry_after_seconds": -1}}]},
            "retry_after_seconds must be a non-negative integer",
        ),
        ({"rules": [{"name": "a", "latency_ms": 1}, {"name": "a", "latency_ms": 1}]}, "rule names must be unique"),
        ({"rules": [{"name": "a", "latency_ms": 1, "deployment": "nope"}]}, "unknown deployment(s): nope"),
        ({"rules": [{"name": f"r{i}", "latency_ms": 1} for i in range(65)]}, "at most 64 rules"),
    ],
)
def test_invalid_fault_rules_are_refused_and_change_nothing(client, body, fragment):
    assert put_rules(client, {"name": "keep", "latency_ms": 1}).status_code == 200
    response = client.put(FAULTS, headers=ADMIN_HEADERS, json=body)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "InvalidFaultRules"
    assert fragment in error["message"]
    assert [rule["name"] for rule in client.get(FAULTS, headers=ADMIN_HEADERS).json()["rules"]] == ["keep"]


@pytest.mark.contract("FAULT-RATE-LIMIT")
def test_rate_limit_fault_is_a_429_with_retry_after(client):
    put_rules(client, {"name": "throttle", "fault": {"type": "rate_limit", "retry_after_seconds": 7}})
    response = chat(client)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "7"
    assert response.headers["retry-after-ms"] == "7000"
    assert response.headers["x-ms-error-code"] == "429"
    assert response.headers["x-foundry-injected-fault"] == "rate_limit"
    error = response.json()["error"]
    assert error["code"] == "429"
    assert "retry after 7 seconds" in error["message"]


@pytest.mark.contract("FAULT-RATE-LIMIT")
def test_rate_limit_retry_after_defaults_to_one_second(client):
    put_rules(client, {"name": "throttle", "fault": {"type": "rate_limit"}})
    assert chat(client).headers["retry-after"] == "1"


@pytest.mark.contract("FAULT-SERVER-ERRORS")
@pytest.mark.parametrize(
    ("fault_type", "status", "code"),
    [("server_error", 500, "InternalServerError"), ("service_unavailable", 503, "ServiceUnavailable")],
)
def test_server_faults(client, fault_type, status, code):
    put_rules(client, {"name": "down", "fault": {"type": fault_type}})
    response = chat(client)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert response.headers["x-ms-error-code"] == code
    assert "retry-after" not in response.headers


@pytest.mark.contract("FAULT-ROUTE-COVERAGE")
@pytest.mark.parametrize(
    ("path", "body"),
    [
        (CHAT_PATH, chat_body("hi")),
        (EMBEDDINGS_PATH, {"input": "hi"}),
        ("/openai/v1/chat/completions", chat_body("hi", model="gpt-demo")),
        ("/openai/v1/embeddings", {"input": "hi", "model": "text-embedding-demo"}),
        ("/openai/v1/responses", {"input": "hi", "model": "gpt-demo"}),
        ("/models/chat/completions?api-version=2024-05-01-preview", chat_body("hi", model="gpt-demo")),
        ("/models/embeddings?api-version=2024-05-01-preview", {"input": ["hi"], "model": "text-embedding-demo"}),
    ],
)
def test_a_fault_covers_every_inference_route(client, path, body):
    assert client.post(path, headers=API_HEADERS, json=body).status_code == 200
    put_rules(client, {"name": "down", "fault": {"type": "service_unavailable"}})
    assert client.post(path, headers=API_HEADERS, json=body).status_code == 503


@pytest.mark.contract("FAULT-ROUTE-COVERAGE")
def test_a_fault_never_masks_auth_or_routing_errors(client):
    put_rules(client, {"name": "down", "fault": {"type": "service_unavailable"}})
    assert client.post(CHAT_PATH, json=chat_body("hi")).status_code == 401
    missing = "/openai/deployments/absent/chat/completions?api-version=2024-10-21"
    assert client.post(missing, headers=API_HEADERS, json=chat_body("hi")).status_code == 404
    assert client.get(FAULTS, headers=ADMIN_HEADERS).json()["rules"][0]["fired"] == 0
    # Non-inference surfaces are outside fault rules.
    assert client.get("/openai/v1/models", headers=API_HEADERS).status_code == 200


@pytest.mark.contract("FAULT-SELECTION")
def test_deployment_selector_and_first_firing_rule_wins(client):
    put_rules(
        client,
        {"name": "other", "deployment": "gpt-nofilter", "fault": {"type": "server_error"}},
        {"name": "first", "fault": {"type": "rate_limit"}},
        {"name": "second", "fault": {"type": "service_unavailable"}},
    )
    assert chat(client).status_code == 429
    nofilter = "/openai/deployments/gpt-nofilter/chat/completions?api-version=2024-10-21"
    assert chat(client, path=nofilter).status_code == 500
    fired = {rule["name"]: rule["fired"] for rule in client.get(FAULTS, headers=ADMIN_HEADERS).json()["rules"]}
    assert fired == {"other": 1, "first": 1, "second": 0}


@pytest.mark.contract("FAULT-SELECTION")
def test_times_stops_a_rule_and_the_next_rule_takes_over(client):
    put_rules(
        client,
        {"name": "twice", "times": 2, "fault": {"type": "rate_limit"}},
        {"name": "then", "times": 1, "fault": {"type": "server_error"}},
    )
    assert [chat(client).status_code for _ in range(5)] == [429, 429, 500, 200, 200]
    fired = {rule["name"]: rule["fired"] for rule in client.get(FAULTS, headers=ADMIN_HEADERS).json()["rules"]}
    assert fired == {"twice": 2, "then": 1}


@pytest.mark.contract("FAULT-SELECTION")
def test_probability_is_reproducible_for_a_seed(client):
    rule = {"name": "flaky", "probability": 0.5, "fault": {"type": "server_error"}}

    def run(seed):
        put_rules(client, rule, seed=seed)
        return [chat(client).status_code for _ in range(24)]

    first = run(7)
    assert run(7) == first
    assert set(first) == {200, 500}
    assert run(8) != first


@pytest.mark.contract("FAULT-SELECTION")
def test_probability_zero_never_fires_and_one_always_does(client):
    put_rules(client, {"name": "never", "probability": 0, "fault": {"type": "server_error"}})
    assert {chat(client).status_code for _ in range(10)} == {200}
    put_rules(client, {"name": "always", "probability": 1, "fault": {"type": "server_error"}})
    assert {chat(client).status_code for _ in range(10)} == {500}


@pytest.mark.contract("FAULT-LATENCY")
def test_latency_rule_delays_a_successful_answer(client):
    put_rules(client, {"name": "slow", "deployment": "gpt-demo", "latency_ms": 120})
    started = time.perf_counter()
    response = chat(client)
    elapsed = time.perf_counter() - started
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"]
    assert elapsed >= 0.12


@pytest.mark.contract("FAULT-LATENCY")
def test_latency_and_fault_combine_in_one_rule(client):
    put_rules(client, {"name": "slow-fail", "latency_ms": 80, "fault": {"type": "service_unavailable"}})
    started = time.perf_counter()
    response = chat(client)
    assert response.status_code == 503
    assert time.perf_counter() - started >= 0.08


@pytest.mark.contract("FAULT-LATENCY")
def test_latency_only_rules_add_up_and_the_first_fault_ends_the_walk():
    rules = FaultRules()
    rules.replace(
        None,
        parse_rule_set(
            {
                "rules": [
                    {"name": "slow-a", "latency_ms": 10},
                    {"name": "elsewhere", "deployment": "other", "latency_ms": 1000},
                    {"name": "slow-b", "latency_ms": 5},
                    {"name": "fail", "latency_ms": 2, "fault": {"type": "server_error"}},
                    {"name": "unreached", "latency_ms": 500, "fault": {"type": "rate_limit"}},
                ]
            }
        )[1],
    )
    decision = rules.decide("gpt-demo")
    assert decision.rules == ("slow-a", "slow-b", "fail")
    assert decision.latency_ms == 17
    assert decision.fault is not None and decision.fault.type == "server_error"
    fired = {rule["name"]: rule["fired"] for rule in rules.snapshot()["rules"]}
    assert fired == {"slow-a": 1, "elsewhere": 0, "slow-b": 1, "fail": 1, "unreached": 0}


def test_decide_without_rules_is_the_shared_no_fault_decision():
    rules = FaultRules()
    assert rules.decide("anything") is rules.decide("other")
    assert rules.decide("anything").fault is None


def test_parse_rule_set_rejects_a_boolean_probability():
    with pytest.raises(FaultError, match="probability"):
        parse_rule_set({"rules": [{"name": "a", "latency_ms": 1, "probability": True}]})


# --- Reset --------------------------------------------------------------------


@pytest.mark.contract("MGMT-RESET")
def test_reset_returns_to_the_config_file(client):
    safety_at_start = client.get("/foundry/management/content-safety", headers=ADMIN_HEADERS).json()
    deployment = {"model": "gpt-4o", "kind": "chat", "content_filter": None}
    assert client.put("/foundry/management/deployments/extra", headers=ADMIN_HEADERS, json=deployment).status_code in (
        200,
        201,
    )
    assert client.delete("/foundry/management/deployments/gpt-nofilter", headers=ADMIN_HEADERS).status_code == 204
    item = {"text": "runtime-only"}
    assert client.put(
        "/foundry/management/blocklists/demo-blocklist/items/runtime", headers=ADMIN_HEADERS, json=item
    ).status_code in (200, 201)
    put_rules(client, {"name": "down", "deployment": "extra", "fault": {"type": "server_error"}})
    assert chat(client, "cache me").headers["x-semantic-cache"] == "miss"
    assert chat(client, "cache me").headers["x-semantic-cache"] == "hit"
    stored = client.post("/openai/v1/responses", headers=API_HEADERS, json={"input": "hi", "model": "gpt-demo"}).json()
    assert client.get(f"/openai/v1/responses/{stored['id']}", headers=API_HEADERS).status_code == 200
    client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("[simulate:violence=6]"))
    assert client.get("/foundry/management/content-safety", headers=ADMIN_HEADERS).json() != safety_at_start

    response = client.post(RESET, headers=ADMIN_HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "reset": True,
        "resource": "test-foundry",
        "deployments": 3,
        "content_filters": ["default"],
        "blocklists": ["demo-blocklist"],
        "cleared": {"semantic_cache_entries": 1, "stored_responses": 1, "fault_rules": 1},
    }

    names = {
        entry["name"]
        for entry in client.get("/foundry/management/deployments", headers=ADMIN_HEADERS).json()["deployments"]
    }
    assert names == {"gpt-demo", "gpt-nofilter", "text-embedding-demo"}
    assert (
        client.get("/foundry/management/blocklists/demo-blocklist/items/runtime", headers=ADMIN_HEADERS).status_code
        == 404
    )
    assert client.get(FAULTS, headers=ADMIN_HEADERS).json() == {"seed": None, "rules": []}
    assert client.get(f"/openai/v1/responses/{stored['id']}", headers=API_HEADERS).status_code == 404
    assert client.get("/foundry/management/content-safety", headers=ADMIN_HEADERS).json() == safety_at_start
    assert chat(client, "cache me").headers["x-semantic-cache"] == "miss"


@pytest.mark.contract("MGMT-RESET")
def test_reset_twice_clears_nothing_the_second_time(client):
    client.post(RESET, headers=ADMIN_HEADERS)
    assert client.post(RESET, headers=ADMIN_HEADERS).json()["cleared"] == {
        "semantic_cache_entries": 0,
        "stored_responses": 0,
        "fault_rules": 0,
    }


@pytest.mark.contract("MGMT-RESET")
def test_reset_keeps_uptime_and_reads_the_file_again(make_client, tmp_path):
    client = make_client()
    before = client.get("/foundry/startup").json()["uptime_seconds"]
    document = base_config()
    document["name"] = "renamed-foundry"
    (tmp_path / "foundry.json").write_text(json.dumps(document), encoding="utf-8")

    assert client.post(RESET, headers=ADMIN_HEADERS).json()["resource"] == "renamed-foundry"
    assert client.get("/").json()["resource"] == "renamed-foundry"
    assert client.get("/foundry/startup").json()["uptime_seconds"] >= before


@pytest.mark.contract("MGMT-RESET")
def test_reset_refuses_an_invalid_file_and_keeps_the_running_state(make_client, tmp_path):
    client = make_client()
    put_rules(client, {"name": "keep", "latency_ms": 1})
    chat(client, "cache me")
    (tmp_path / "foundry.json").write_text("{not json", encoding="utf-8")

    response = client.post(RESET, headers=ADMIN_HEADERS)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "BaselineInvalid"
    assert [rule["name"] for rule in client.get(FAULTS, headers=ADMIN_HEADERS).json()["rules"]] == ["keep"]
    assert chat(client, "cache me").headers["x-semantic-cache"] == "hit"


@pytest.mark.contract("MGMT-RESET")
def test_reset_reads_no_body(client):
    assert client.post(RESET, headers=ADMIN_HEADERS, content=b"not json").status_code == 200


def test_a_deployment_a_fault_rule_names_cannot_be_deleted(client):
    # The PUT refuses a rule for a deployment that is not loaded, so a delete may not leave one behind.
    rules = {"rules": [{"name": "slow", "deployment": "gpt-nofilter", "latency_ms": 1}]}
    assert client.put("/foundry/management/faults", headers=ADMIN_HEADERS, json=rules).status_code == 200
    refused = client.delete("/foundry/management/deployments/gpt-nofilter", headers=ADMIN_HEADERS)
    assert refused.status_code == 409
    assert refused.json()["error"]["message"] == "Deployment 'gpt-nofilter' is used by fault rule(s) ['slow']."
    assert client.get("/foundry/management/deployments/gpt-nofilter", headers=ADMIN_HEADERS).status_code == 200

    assert client.delete("/foundry/management/faults", headers=ADMIN_HEADERS).status_code == 200
    assert client.delete("/foundry/management/deployments/gpt-nofilter", headers=ADMIN_HEADERS).status_code == 204
