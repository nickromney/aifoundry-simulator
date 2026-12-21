from __future__ import annotations

import json

import pytest

from app.config import ConfigError, load_config
from tests.conftest import API_HEADERS, base_config


def write_config(tmp_path, document) -> str:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return str(path)


@pytest.mark.contract("CONFIG-LOAD")
def test_load_valid_config(tmp_path):
    config = load_config(write_config(tmp_path, base_config()))
    assert config.name == "test-foundry"
    assert set(config.deployments) == {"gpt-demo", "gpt-nofilter", "text-embedding-demo"}
    gpt = config.deployments["gpt-demo"]
    assert config.cache_settings_for(gpt).enabled is True
    assert config.cache_settings_for(gpt).embeddings_deployment == "text-embedding-demo"
    assert config.filter_policy_for(gpt) is not None
    assert config.filter_policy_for(config.deployments["gpt-nofilter"]) is None


@pytest.mark.contract("CONFIG-LOAD")
def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError, match="cannot read config file"):
        load_config(tmp_path / "absent.json")


@pytest.mark.contract("CONFIG-LOAD")
def test_invalid_json_raises(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(path)


@pytest.mark.contract("CONFIG-VALIDATION")
def test_duplicate_deployment_rejected(tmp_path):
    document = base_config()
    document["deployments"].append(dict(document["deployments"][0]))
    with pytest.raises(ConfigError, match="duplicate deployment name"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
def test_unknown_content_filter_reference_rejected(tmp_path):
    document = base_config()
    document["deployments"][0]["content_filter"] = "nonexistent"
    with pytest.raises(ConfigError, match="unknown content filter"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
def test_cache_requires_embeddings_deployment(tmp_path):
    document = base_config()
    document["semantic_cache"]["embeddings_deployment"] = None
    with pytest.raises(ConfigError, match="embeddings_deployment"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
def test_cache_embeddings_deployment_must_be_embeddings_kind(tmp_path):
    document = base_config()
    document["semantic_cache"]["embeddings_deployment"] = "gpt-nofilter"
    with pytest.raises(ConfigError, match="must reference an"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
def test_score_threshold_range_enforced(tmp_path):
    document = base_config()
    document["semantic_cache"]["score_threshold"] = 1.5
    with pytest.raises(ConfigError, match="score_threshold"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
def test_api_keys_required_without_anonymous(tmp_path):
    document = base_config()
    document["auth"] = {"api_keys": []}
    with pytest.raises(ConfigError, match="api_keys must contain at least one key"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
def test_unknown_blocklist_reference_rejected(tmp_path):
    document = base_config()
    document["content_filters"][0]["blocklists"] = ["missing-list"]
    with pytest.raises(ConfigError, match="unknown blocklist"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
def test_unknown_category_rejected(tmp_path):
    document = base_config()
    document["content_filters"][0]["categories"]["profanity"] = "medium"
    with pytest.raises(ConfigError, match="unknown category"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION", "CONFIG-REGEX-VALIDATION")
def test_invalid_blocklist_regex_rejected(tmp_path):
    document = base_config()
    document["blocklists"][0]["items"][0] = {"text": "[", "is_regex": True}
    with pytest.raises(ConfigError, match="invalid regular expression"):
        load_config(write_config(tmp_path, document))
    # Too large a repeat count is an OverflowError to the compiler, not an re.error.
    document["blocklists"][0]["items"][0] = {"text": "a{99999999999}", "is_regex": True}
    with pytest.raises(ConfigError, match="invalid regular expression: the repetition number is too large"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-DEFAULT-FILTER")
def test_default_filter_synthesised_when_absent(tmp_path):
    document = base_config()
    document["content_filters"] = []
    document["blocklists"] = []
    config = load_config(write_config(tmp_path, document))
    assert "default" in config.content_filters
    assert config.content_filters["default"].block_threshold("hate") == 4


@pytest.mark.contract("CONFIG-LOAD")
def test_lexicon_overrides_merge(tmp_path):
    document = base_config()
    document["content_safety"]["lexicons"] = {"violence": {"6": ["annihilate"], "2": []}}
    config = load_config(write_config(tmp_path, document))
    assert "annihilate" in config.lexicons["violence"][6]
    assert config.lexicons["violence"][2] == ()
    # untouched categories keep the shipped defaults
    assert config.lexicons["hate"][2]


def empty_project() -> dict:
    """The fully empty project: no deployments, content filters or blocklists."""
    document = base_config()
    document["deployments"] = []
    document["content_filters"] = []
    document["blocklists"] = []
    document["semantic_cache"] = {"enabled": False}
    return document


@pytest.mark.contract("CONFIG-ZERO-RESOURCES")
@pytest.mark.parametrize("mutate", ["empty", "absent"])
def test_zero_deployments_load(tmp_path, mutate):
    document = base_config()
    document["semantic_cache"] = {"enabled": False}
    if mutate == "empty":
        document["deployments"] = []
    else:
        del document["deployments"]
    config = load_config(write_config(tmp_path, document))
    assert config.deployments == {}


@pytest.mark.contract("CONFIG-VALIDATION", "CONFIG-ZERO-RESOURCES")
@pytest.mark.parametrize("value", [{}, "gpt", None, 3])
def test_deployments_must_still_be_a_list(tmp_path, value):
    document = base_config()
    document["deployments"] = value
    with pytest.raises(ConfigError, match="deployments must be a list"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-ZERO-RESOURCES")
def test_fully_empty_project_loads(tmp_path):
    config = load_config(write_config(tmp_path, empty_project()))
    assert config.deployments == {}
    assert config.blocklists == {}
    assert set(config.content_filters) == {"default"}


# Entra role names.


def _entra_document(roles: list[str]) -> dict:
    document = base_config()
    document["auth"]["entra"] = {
        "enabled": True,
        "trusted_issuers": [{"issuer": "https://issuer.test", "jwks_uri": "https://issuer.test/jwks"}],
        "audiences": ["https://cognitiveservices.azure.com"],
        "role_assignments": {"principal": roles},
    }
    return document


@pytest.mark.contract("CONFIG-ENTRA-ROLES")
def test_unknown_entra_role_rejected_with_the_known_ones_listed(tmp_path):
    with pytest.raises(ConfigError, match="Not A Real Role") as caught:
        load_config(write_config(tmp_path, _entra_document(["Cognitive Services User", "Not A Real Role"])))
    message = str(caught.value)
    assert "auth.entra.role_assignments.principal" in message
    for known in ("Azure AI User", "Foundry User", "Cognitive Services OpenAI Contributor", "Cognitive Services User"):
        assert known in message


@pytest.mark.contract("CONFIG-ENTRA-ROLES")
def test_every_known_entra_role_loads(tmp_path):
    from app.auth import SURFACE_ROLES

    known = sorted(set().union(*SURFACE_ROLES.values()))
    assert len(known) == 5
    config = load_config(write_config(tmp_path, _entra_document(known)))
    assert set(config.auth.entra.role_assignments["principal"]) == set(known)


@pytest.mark.contract("CONFIG-ENTRA-ROLES")
@pytest.mark.parametrize("example", ["examples/foundry.json", "examples/foundry.keyless.json"])
def test_shipped_examples_still_load(example):
    from pathlib import Path

    config = load_config(Path(__file__).resolve().parents[1] / example)
    assert config.deployments


# semantic_cache.embeddings_deployment, enabled or not.


@pytest.mark.contract("CONFIG-CACHE-REFERENCES")
@pytest.mark.parametrize("target", ["missing", "gpt-nofilter"])
@pytest.mark.parametrize("enabled", [True, False])
def test_root_embeddings_deployment_must_exist_and_be_embeddings(tmp_path, enabled, target):
    document = base_config()
    document["semantic_cache"] = {"enabled": enabled, "embeddings_deployment": target}
    for deployment in document["deployments"]:
        deployment.pop("semantic_cache", None)
    with pytest.raises(ConfigError, match="embeddings_deployment"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-CACHE-REFERENCES")
@pytest.mark.parametrize("target", ["missing", "gpt-nofilter"])
@pytest.mark.parametrize("enabled", [True, False])
def test_deployment_embeddings_deployment_must_exist_and_be_embeddings(tmp_path, enabled, target):
    document = base_config()
    document["deployments"][1]["semantic_cache"] = {"enabled": enabled, "embeddings_deployment": target}
    with pytest.raises(ConfigError, match="embeddings_deployment"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-CACHE-REFERENCES")
def test_root_embeddings_deployment_without_any_deployment_is_rejected(tmp_path):
    # Decision: a root default that names a deployment is a reference like any other.
    # With no deployments it dangles, and nothing at runtime could create the target
    # before the first request, so the file fails to load instead of starting half-valid.
    document = empty_project()
    document["semantic_cache"] = {"enabled": False, "embeddings_deployment": "text-embedding-demo"}
    with pytest.raises(ConfigError, match="text-embedding-demo"):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
@pytest.mark.parametrize(
    ("field", "value", "problem"),
    [
        ("latency_ms", True, "latency_ms must be an integer from 0 to 600000"),
        ("latency_ms", 600_001, "latency_ms must be an integer from 0 to 600000"),
        ("latency_ms", 10**400, "latency_ms must be an integer from 0 to 600000"),
        ("dimensions", True, "dimensions must be an integer between 8 and 4096"),
        ("tokens_per_minute", 10**12 + 1, "tokens_per_minute must be at most 1000000000000"),
        ("requests_per_minute", 10**400, "requests_per_minute must be at most 1000000000000"),
    ],
)
def test_a_deployment_number_is_a_whole_number_the_simulator_can_count_with(tmp_path, field, value, problem):
    # A value past a float's range was taken, and then every request to the deployment failed.
    document = base_config()
    document["deployments"][0][field] = value
    with pytest.raises(ConfigError, match=problem):
        load_config(write_config(tmp_path, document))


@pytest.mark.contract("CONFIG-VALIDATION")
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("score_threshold", True),
        ("score_threshold", 10**400),
        ("ttl_seconds", True),
        ("max_entries", True),
    ],
)
def test_a_cache_number_is_not_a_boolean_or_past_its_range(tmp_path, field, value):
    document = base_config()
    document["semantic_cache"][field] = value
    with pytest.raises(ConfigError, match=f"semantic_cache.{field} must be"):
        load_config(write_config(tmp_path, document))


def test_the_largest_numbers_a_deployment_takes_are_served(make_client):
    document = base_config()
    document["deployments"][1].update(
        {"tokens_per_minute": 10**12, "requests_per_minute": 10**12, "latency_ms": 0, "content_filter": None}
    )
    client = make_client(document)
    path = "/openai/deployments/gpt-nofilter/chat/completions?api-version=2024-10-21"
    reply = client.post(path, headers=API_HEADERS, json={"messages": [{"role": "user", "content": "hi"}]})
    assert reply.status_code == 200
    assert reply.headers["x-ratelimit-limit-requests"] == str(10**12)


@pytest.mark.contract("CONFIG-VALIDATION")
@pytest.mark.parametrize(
    "pattern",
    [
        "(a+)+$",
        "(a*)*b",
        "(?:a+)*!",
        "((a+))+$",
        r"(\w+\s?)+$",
        r"(\.?\d+)+$",
        "(a+?)+$",
        "(a+){20,}$",
        "x(?:y|(z+)+)w",
        "(?=(a+)+b)a",
        "(^a+$)+b",
    ],
)
def test_a_regex_item_that_repeats_a_repeat_is_refused(tmp_path, pattern):
    # ``re`` has no time limit, and "(a+)+$" doubles its work with every "a" before a "!".
    document = base_config()
    document["blocklists"][0]["items"][0] = {"text": pattern, "is_regex": True}
    with pytest.raises(ConfigError, match="repeats a repeat"):
        load_config(write_config(tmp_path, document))


@pytest.mark.parametrize(
    "pattern",
    [
        "a+b+c*",
        r"(\d+\.)+\d+",
        r"(\d{1,3}\.){3}\d{1,3}",
        "(foo|bar)+",
        "(a+|b)+c",
        "(a+)?b",
        "(a+){2}b",
        "(a{2})+b",
        "(a+)++b",
        "(?>a+)+b",
        r"internal-codename-\w+",
        r"(ab+c)+",
    ],
)
def test_a_regex_item_whose_repeats_cannot_trade_places_is_taken(pattern):
    from app.config import blocklist_pattern

    assert blocklist_pattern(pattern).pattern == pattern


@pytest.mark.contract("CONFIG-VALIDATION")
@pytest.mark.parametrize("field", ["api_keys", "admin_keys"])
@pytest.mark.parametrize("key", ["ключ-€", "key\n", " key", "key ", "k\tey", "caf\u00e9", "\x7f"])
def test_a_key_no_header_can_carry_is_refused(tmp_path, field, key):
    # A header is ASCII without control characters, trimmed at both ends: such a key was loaded and never matched.
    document = base_config()
    document["auth"][field] = [key]
    with pytest.raises(ConfigError, match=f"auth.{field} must hold keys of printable ASCII"):
        load_config(write_config(tmp_path, document))


def test_a_key_of_any_printable_ascii_is_taken_and_presented(make_client):
    key = "a key ~!@#$%^&*()_+{}|:\"<>?`-=[]\\;',./ 9"
    document = base_config()
    document["auth"]["api_keys"] = [key]
    client = make_client(document)
    path = "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21"
    body = {"messages": [{"role": "user", "content": "hi"}]}
    assert client.post(path, headers={"api-key": key}, json=body).status_code == 200
