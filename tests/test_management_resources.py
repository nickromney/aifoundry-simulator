"""Writable management resources (ADR 0002).

The round-trip test checks what a declarative client such as the Terraform
provider needs from every writable resource: one URL, a repeatable PUT that
replaces the resource, a GET that returns what the PUT stored and that a PUT
accepts back unchanged, unknown fields rejected, and the resource gone after
DELETE. The other tests check that a write changes behaviour and that the
loaded state stays valid.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.management_resources import KINDS
from tests.conftest import ADMIN_HEADERS, API_HEADERS, base_config, chat_body

M = "/foundry/management"


def _setup_blocklist(client) -> None:
    assert client.put(f"{M}/blocklists/rt-list", json={}, headers=ADMIN_HEADERS).status_code == 201


# (url, setup, full body, edited body). Each body sets every writable field.
RESOURCES: dict[str, tuple[str, Any, dict[str, Any], dict[str, Any]]] = {
    "deployment": (
        f"{M}/deployments/rt-chat",
        None,
        {
            "model": "gpt-4.1",
            "kind": "chat",
            "content_filter": "default",
            "latency_ms": 5,
            "dimensions": 256,
            "tokens_per_minute": 1000,
            "requests_per_minute": 6,
            "request_window_seconds": 10,
            "sku": "DataZoneStandard",
            "model_version": "2025-04-14",
            "version_upgrade_option": "NoAutoUpgrade",
            "semantic_cache": {
                "enabled": True,
                "score_threshold": 0.2,
                "ttl_seconds": 60,
                "max_entries": 10,
                "embeddings_deployment": "text-embedding-demo",
            },
        },
        {
            "model": "gpt-4.1-mini",
            "kind": "chat",
            "content_filter": None,
            "latency_ms": 0,
            "dimensions": 256,
            "tokens_per_minute": None,
            "requests_per_minute": None,
            "request_window_seconds": 60,
            "sku": "GlobalStandard",
            "model_version": None,
            "version_upgrade_option": "OnceNewDefaultVersionAvailable",
            "semantic_cache": None,
        },
    ),
    "content_filter": (
        f"{M}/content-filters/rt-strict",
        None,
        {
            "categories": {"hate": "low", "self_harm": "low", "sexual": "high", "violence": "off"},
            "prompt_shield": False,
            "blocklists": ["demo-blocklist"],
            "output_filter": False,
            "output_categories": {"hate": "high", "self_harm": "off", "sexual": "low", "violence": "medium"},
            "prompt_shield_blocking": False,
            "output_blocklists": ["demo-blocklist"],
            "annotate_blocklists": ["demo-blocklist"],
        },
        {
            "categories": {"hate": "medium", "self_harm": "medium", "sexual": "medium", "violence": "medium"},
            "prompt_shield": True,
            "blocklists": [],
            "output_filter": True,
            "output_categories": {},
            "prompt_shield_blocking": True,
            "output_blocklists": [],
            "annotate_blocklists": [],
        },
    ),
    "blocklist": (
        f"{M}/blocklists/rt-terms",
        None,
        {"description": "Round-trip terms"},
        {"description": ""},
    ),
    "blocklist_item": (
        f"{M}/blocklists/rt-list/items/rt-item",
        _setup_blocklist,
        {"text": "project-\\w+", "is_regex": True, "description": "Codenames"},
        {"text": "plain", "is_regex": False, "description": ""},
    ),
}


def _strip_identity(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in ("name", "item_id")}


@pytest.mark.contract("MGMT-RESOURCE-ROUND-TRIP")
@pytest.mark.parametrize("resource", sorted(RESOURCES))
def test_resource_round_trip(client, resource):
    url, setup, body, edited = RESOURCES[resource]
    if setup is not None:
        setup(client)

    assert client.get(url, headers=ADMIN_HEADERS).status_code == 404

    created = client.put(url, json=body, headers=ADMIN_HEADERS)
    assert created.status_code == 201, created.text
    assert _strip_identity(created.json()) == body

    read = client.get(url, headers=ADMIN_HEADERS)
    assert read.status_code == 200
    assert read.json() == created.json()

    # A repeated PUT changes nothing.
    again = client.put(url, json=body, headers=ADMIN_HEADERS)
    assert again.status_code == 200
    assert again.json() == read.json()

    # GET, edit, PUT: the body a GET returns is accepted back, identity included.
    echoed = client.put(url, json=read.json(), headers=ADMIN_HEADERS)
    assert echoed.status_code == 200, echoed.text
    assert echoed.json() == read.json()

    # A PUT replaces the whole resource.
    replaced = client.put(url, json=edited, headers=ADMIN_HEADERS)
    assert replaced.status_code == 200, replaced.text
    assert _strip_identity(client.get(url, headers=ADMIN_HEADERS).json()) == edited

    assert client.put(url, json={**body, "surprise": 1}, headers=ADMIN_HEADERS).status_code == 422
    identity = "item_id" if resource == "blocklist_item" else "name"
    assert client.put(url, json={**body, identity: "other"}, headers=ADMIN_HEADERS).status_code == 422
    assert client.put(url, json=[body], headers=ADMIN_HEADERS).status_code == 422

    assert client.delete(url, headers=ADMIN_HEADERS).status_code == 204
    assert client.get(url, headers=ADMIN_HEADERS).status_code == 404
    assert client.delete(url, headers=ADMIN_HEADERS).status_code == 404


@pytest.mark.contract("MGMT-RESOURCE-ROUND-TRIP")
@pytest.mark.parametrize("resource", sorted(RESOURCES))
def test_resource_writes_need_admin_key(client, resource):
    url, setup, body, _ = RESOURCES[resource]
    if setup is not None:
        setup(client)
    assert client.put(url, json=body).status_code == 401
    assert client.get(url).status_code == 401
    assert client.delete(url).status_code == 401


@pytest.mark.contract("MGMT-RESOURCE-ROUND-TRIP")
def test_invalid_json_is_rejected(client):
    response = client.put(
        f"{M}/blocklists/x", content=b"{not json", headers={**ADMIN_HEADERS, "content-type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "InvalidRequestBody"


@pytest.mark.contract("MGMT-DEPLOYMENT-WRITE")
def test_put_deployment_omitted_fields_take_config_defaults(client):
    response = client.put(f"{M}/deployments/minimal", json={"model": "gpt-4o"}, headers=ADMIN_HEADERS)
    assert response.status_code == 201
    assert response.json() == {
        "name": "minimal",
        "model": "gpt-4o",
        "kind": "chat",
        "content_filter": "default",
        "latency_ms": 0,
        "dimensions": 256,
        "tokens_per_minute": None,
        "requests_per_minute": None,
        "request_window_seconds": 60,
        "sku": "GlobalStandard",
        "model_version": None,
        "version_upgrade_option": "OnceNewDefaultVersionAvailable",
        "semantic_cache": None,
    }
    for field, bad in (("sku", "Premium"), ("version_upgrade_option", "Never"), ("model_version", "")):
        refused = client.put(f"{M}/deployments/minimal", json={"model": "gpt-4o", field: bad}, headers=ADMIN_HEADERS)
        assert refused.status_code == 422, field
    listed = client.get(f"{M}/deployments", headers=ADMIN_HEADERS).json()["deployments"]
    assert {d["sku"] for d in listed} == {"GlobalStandard"}


@pytest.mark.contract("MGMT-DEPLOYMENT-WRITE")
def test_partial_semantic_cache_fills_from_root_defaults(client):
    response = client.put(
        f"{M}/deployments/cached",
        json={"model": "gpt-4o", "semantic_cache": {"enabled": True}},
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 201
    assert response.json()["semantic_cache"] == {
        "enabled": True,
        "score_threshold": 0.1,
        "ttl_seconds": 300,
        "max_entries": 512,
        "embeddings_deployment": "text-embedding-demo",
    }


@pytest.mark.contract("MGMT-DEPLOYMENT-WRITE")
def test_new_deployment_serves_inference_and_deleted_one_does_not(client):
    path = "/openai/deployments/tf-chat/chat/completions?api-version=2024-10-21"
    assert client.post(path, json=chat_body("hello"), headers=API_HEADERS).status_code == 404

    put = client.put(
        f"{M}/deployments/tf-chat", json={"model": "gpt-4.1", "content_filter": None}, headers=ADMIN_HEADERS
    )
    assert put.status_code == 201
    served = client.post(path, json=chat_body("hello"), headers=API_HEADERS)
    assert served.status_code == 200
    listed = client.get(f"{M}/deployments", headers=ADMIN_HEADERS).json()["deployments"]
    assert "tf-chat" in [deployment["name"] for deployment in listed]

    assert client.delete(f"{M}/deployments/tf-chat", headers=ADMIN_HEADERS).status_code == 204
    assert client.post(path, json=chat_body("hello"), headers=API_HEADERS).status_code == 404


@pytest.mark.contract("MGMT-DEPLOYMENT-WRITE")
def test_deployment_write_validates_references(client):
    unknown_filter = client.put(
        f"{M}/deployments/x", json={"model": "m", "content_filter": "missing"}, headers=ADMIN_HEADERS
    )
    assert unknown_filter.status_code == 422
    assert "unknown content filter 'missing'" in unknown_filter.json()["error"]["message"]

    chat_as_embeddings = client.put(
        f"{M}/deployments/x",
        json={"model": "m", "semantic_cache": {"enabled": True, "embeddings_deployment": "gpt-nofilter"}},
        headers=ADMIN_HEADERS,
    )
    assert chat_as_embeddings.status_code == 422

    bad_kind = client.put(f"{M}/deployments/x", json={"model": "m", "kind": "audio"}, headers=ADMIN_HEADERS)
    assert bad_kind.status_code == 422
    assert client.get(f"{M}/deployments/x", headers=ADMIN_HEADERS).status_code == 404


@pytest.mark.contract("MGMT-DEPLOYMENT-WRITE")
def test_embeddings_deployment_used_by_a_cache_cannot_go(client):
    # gpt-demo caches through text-embedding-demo.
    deleted = client.delete(f"{M}/deployments/text-embedding-demo", headers=ADMIN_HEADERS)
    assert deleted.status_code == 409
    assert deleted.json()["error"]["code"] == "Conflict"

    retyped = client.put(
        f"{M}/deployments/text-embedding-demo", json={"model": "m", "kind": "chat"}, headers=ADMIN_HEADERS
    )
    assert retyped.status_code == 422
    assert client.get(f"{M}/deployments/text-embedding-demo", headers=ADMIN_HEADERS).json()["kind"] == "embeddings"


@pytest.mark.contract("MGMT-DEPLOYMENT-WRITE")
def test_deployment_write_flushes_semantic_cache(client):
    prompt = chat_body("What is the capital of France?")
    client.post(
        "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21", json=prompt, headers=API_HEADERS
    )
    assert client.get(f"{M}/semantic-cache", headers=ADMIN_HEADERS).json()["partitions"]

    current = client.get(f"{M}/deployments/gpt-demo", headers=ADMIN_HEADERS).json()
    assert client.put(f"{M}/deployments/gpt-demo", json=current, headers=ADMIN_HEADERS).status_code == 200
    assert client.get(f"{M}/semantic-cache", headers=ADMIN_HEADERS).json()["partitions"] == {}


@pytest.mark.contract("MGMT-CONTENT-FILTER-WRITE")
def test_content_filter_write_changes_filtering(client):
    path = "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21"
    # "kill" is a low-severity violence term: medium lets it through.
    assert client.post(path, json=chat_body("kill the process"), headers=API_HEADERS).status_code == 200

    current = client.get(f"{M}/content-filters/default", headers=ADMIN_HEADERS).json()
    current["categories"]["violence"] = "low"
    assert client.put(f"{M}/content-filters/default", json=current, headers=ADMIN_HEADERS).status_code == 200

    blocked = client.post(path, json=chat_body("kill the process"), headers=API_HEADERS)
    assert blocked.status_code == 400
    assert blocked.json()["error"]["code"] == "content_filter"


@pytest.mark.contract("MGMT-CONTENT-FILTER-WRITE")
def test_content_filter_write_validates_references(client):
    unknown = client.put(f"{M}/content-filters/x", json={"blocklists": ["missing"]}, headers=ADMIN_HEADERS)
    assert unknown.status_code == 422
    bad_level = client.put(f"{M}/content-filters/x", json={"categories": {"hate": "max"}}, headers=ADMIN_HEADERS)
    assert bad_level.status_code == 422

    # `default` is built in and has its own refusal; use a custom filter that is in use.
    client.put(f"{M}/content-filters/custom", json={}, headers=ADMIN_HEADERS)
    client.put(f"{M}/deployments/uses-custom", json={"model": "m", "content_filter": "custom"}, headers=ADMIN_HEADERS)
    in_use = client.delete(f"{M}/content-filters/custom", headers=ADMIN_HEADERS)
    assert in_use.status_code == 409
    assert "uses-custom" in in_use.json()["error"]["message"]


@pytest.mark.contract("MGMT-CONTENT-FILTER-WRITE")
def test_omitted_categories_read_back_as_medium(client):
    response = client.put(f"{M}/content-filters/lenient", json={"categories": {"hate": "off"}}, headers=ADMIN_HEADERS)
    assert response.json()["categories"] == {
        "hate": "off",
        "self_harm": "medium",
        "sexual": "medium",
        "violence": "medium",
    }


@pytest.mark.contract("MGMT-BLOCKLIST-WRITE")
def test_blocklist_item_blocks_prompts_on_a_filter_that_uses_it(client):
    path = "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21"
    assert client.post(path, json=chat_body("tell me about falcon"), headers=API_HEADERS).status_code == 200

    assert client.put(f"{M}/blocklists/birds", json={"description": "x"}, headers=ADMIN_HEADERS).status_code == 201
    item = client.put(f"{M}/blocklists/birds/items/falcon", json={"text": "falcon"}, headers=ADMIN_HEADERS)
    assert item.status_code == 201
    current = client.get(f"{M}/content-filters/default", headers=ADMIN_HEADERS).json()
    current["blocklists"].append("birds")
    assert client.put(f"{M}/content-filters/default", json=current, headers=ADMIN_HEADERS).status_code == 200

    assert client.post(path, json=chat_body("tell me about falcon"), headers=API_HEADERS).status_code == 400
    assert client.delete(f"{M}/blocklists/birds", headers=ADMIN_HEADERS).status_code == 409
    # A list used only to filter completions, or only to annotate, is still in use.
    for key in ("output_blocklists", "annotate_blocklists"):
        moved = {**current, "blocklists": [n for n in current["blocklists"] if n != "birds"], key: ["birds"]}
        assert client.put(f"{M}/content-filters/default", json=moved, headers=ADMIN_HEADERS).status_code == 200
        refused = client.delete(f"{M}/blocklists/birds", headers=ADMIN_HEADERS)
        assert refused.status_code == 409 and "default" in refused.json()["error"]["message"]


@pytest.mark.contract("MGMT-BLOCKLIST-WRITE")
def test_blocklist_put_keeps_items_and_config_items_are_addressable(client):
    # Config items get ids "<blocklist>-<index>".
    item = client.get(f"{M}/blocklists/demo-blocklist/items/demo-blocklist-0", headers=ADMIN_HEADERS)
    assert item.json() == {
        "item_id": "demo-blocklist-0",
        "text": "contoso-secret-project",
        "is_regex": False,
        "description": "",
    }
    assert client.put(f"{M}/blocklists/demo-blocklist", json={}, headers=ADMIN_HEADERS).status_code == 200
    assert client.get(f"{M}/blocklists/demo-blocklist", headers=ADMIN_HEADERS).json()["description"] == ""
    assert client.get(f"{M}/blocklists/demo-blocklist/items/demo-blocklist-0", headers=ADMIN_HEADERS).status_code == 200


@pytest.mark.contract("MGMT-BLOCKLIST-WRITE")
def test_blocklist_item_guards(client):
    assert client.put(f"{M}/blocklists/missing/items/a", json={"text": "a"}, headers=ADMIN_HEADERS).status_code == 404
    assert client.get(f"{M}/blocklists/missing/items/a", headers=ADMIN_HEADERS).status_code == 404
    bad_regex = client.put(
        f"{M}/blocklists/demo-blocklist/items/a", json={"text": "(", "is_regex": True}, headers=ADMIN_HEADERS
    )
    assert bad_regex.status_code == 422
    # A repeat count or a nesting the compiler cannot hold is not an re.error, and is refused as one.
    for text in ("a{99999999999}", "(" * 3000 + ")" * 3000):
        beyond = client.put(
            f"{M}/blocklists/demo-blocklist/items/a", json={"text": text, "is_regex": True}, headers=ADMIN_HEADERS
        )
        assert beyond.status_code == 422
        assert "invalid regular expression: " in beyond.json()["error"]["message"]
    assert client.put(f"{M}/blocklists/demo-blocklist/items/a", json={}, headers=ADMIN_HEADERS).status_code == 422
    bad_description = client.put(f"{M}/blocklists/demo-blocklist", json={"description": 3}, headers=ADMIN_HEADERS)
    assert bad_description.status_code == 422


@pytest.mark.contract("MGMT-RESOURCE-ROUND-TRIP")
def test_writes_are_per_app_instance(make_client):
    first = make_client(base_config())
    second = make_client(base_config())
    assert first.put(f"{M}/deployments/only-here", json={"model": "m"}, headers=ADMIN_HEADERS).status_code == 201
    assert second.get(f"{M}/deployments/only-here", headers=ADMIN_HEADERS).status_code == 404


# The built-in `default` content filter.


@pytest.mark.contract("MGMT-DEFAULT-FILTER")
def test_built_in_default_filter_cannot_be_deleted(make_client):
    document = base_config()
    # No deployment uses `default`, so the refusal is not about a reference.
    for deployment in document["deployments"]:
        deployment["content_filter"] = None
    client = make_client(document)

    refused = client.delete(f"{M}/content-filters/default", headers=ADMIN_HEADERS)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "Conflict"
    message = refused.json()["error"]["message"]
    assert "built in" in message and "PUT" in message
    assert client.get(f"{M}/content-filters/default", headers=ADMIN_HEADERS).status_code == 200
    assert "default" in client.get(f"{M}/status", headers=ADMIN_HEADERS).json()["content_filters"]


@pytest.mark.contract("MGMT-DEFAULT-FILTER")
def test_default_filter_can_be_replaced_and_omitting_content_filter_still_works(client):
    replaced = client.put(
        f"{M}/content-filters/default",
        json={"categories": {"violence": "high"}, "blocklists": []},
        headers=ADMIN_HEADERS,
    )
    assert replaced.status_code == 200
    assert replaced.json()["categories"]["violence"] == "high"
    assert client.delete(f"{M}/content-filters/default", headers=ADMIN_HEADERS).status_code == 409

    created = client.put(f"{M}/deployments/no-filter-field", json={"model": "m"}, headers=ADMIN_HEADERS)
    assert created.status_code == 201
    assert created.json()["content_filter"] == "default"


# Who references what: one answer, used by every conflict message.


@pytest.mark.contract("MGMT-REFERENCE-CONFLICTS")
def test_deleting_a_cache_embeddings_deployment_names_the_deployments_using_it(client):
    refused = client.delete(f"{M}/deployments/text-embedding-demo", headers=ADMIN_HEADERS)
    assert refused.status_code == 409
    message = refused.json()["error"]["message"]
    assert "text-embedding-demo" in message
    # gpt-nofilter has the cache disabled but still names the target (inherited from the root).
    assert "is used by deployment(s) ['gpt-demo', 'gpt-nofilter'] and by the root semantic_cache defaults" in message
    assert "must reference an embeddings deployment" not in message
    assert client.get(f"{M}/deployments/text-embedding-demo", headers=ADMIN_HEADERS).status_code == 200


@pytest.mark.contract("MGMT-REFERENCE-CONFLICTS")
def test_conflict_messages_share_one_style(client):
    # `default` is built in, so use a custom filter that a deployment references.
    client.put(f"{M}/content-filters/strict", json={}, headers=ADMIN_HEADERS)
    client.put(f"{M}/deployments/uses-strict", json={"model": "m", "content_filter": "strict"}, headers=ADMIN_HEADERS)
    filter_refused = client.delete(f"{M}/content-filters/strict", headers=ADMIN_HEADERS)
    assert (
        filter_refused.json()["error"]["message"] == "Content filter 'strict' is used by deployment(s) ['uses-strict']."
    )
    blocklist_refused = client.delete(f"{M}/blocklists/demo-blocklist", headers=ADMIN_HEADERS)
    assert blocklist_refused.json()["error"]["message"] == (
        "Blocklist 'demo-blocklist' is used by content filter(s) ['default']."
    )


@pytest.mark.contract("MGMT-REFERENCE-CONFLICTS")
def test_root_cache_default_names_its_embeddings_deployment(client):
    # Remove the only chat deployment that uses the cache; the root defaults still name the target.
    assert client.delete(f"{M}/deployments/gpt-demo", headers=ADMIN_HEADERS).status_code == 204
    refused = client.delete(f"{M}/deployments/text-embedding-demo", headers=ADMIN_HEADERS)
    assert refused.status_code == 409
    assert "root semantic_cache" in refused.json()["error"]["message"]


# A dangling embeddings_deployment is refused whether or not the cache is enabled.


@pytest.mark.contract("MGMT-REFERENCE-CONFLICTS")
@pytest.mark.parametrize("enabled", [True, False])
def test_dangling_embeddings_deployment_is_refused_on_write(client, enabled):
    for target in ("missing", "gpt-nofilter"):
        response = client.put(
            f"{M}/deployments/x",
            json={"model": "m", "semantic_cache": {"enabled": enabled, "embeddings_deployment": target}},
            headers=ADMIN_HEADERS,
        )
        assert response.status_code == 422, (enabled, target, response.text)
        assert "embeddings_deployment" in response.json()["error"]["message"]
    assert client.get(f"{M}/deployments/x", headers=ADMIN_HEADERS).status_code == 404


@pytest.mark.contract("MGMT-REFERENCE-CONFLICTS")
def test_a_deployment_naming_itself_can_still_be_deleted(client):
    body = {"model": "m", "kind": "embeddings", "semantic_cache": {"enabled": False, "embeddings_deployment": "e2"}}
    assert client.put(f"{M}/deployments/e2", json=body, headers=ADMIN_HEADERS).status_code == 201
    assert client.delete(f"{M}/deployments/e2", headers=ADMIN_HEADERS).status_code == 204


@pytest.mark.contract("MGMT-REFERENCE-CONFLICTS")
def test_disabled_cache_still_pins_its_embeddings_deployment(client):
    client.put(f"{M}/deployments/emb2", json={"model": "e", "kind": "embeddings"}, headers=ADMIN_HEADERS)
    created = client.put(
        f"{M}/deployments/chat2",
        json={"model": "m", "semantic_cache": {"enabled": False, "embeddings_deployment": "emb2"}},
        headers=ADMIN_HEADERS,
    )
    assert created.status_code == 201
    refused = client.delete(f"{M}/deployments/emb2", headers=ADMIN_HEADERS)
    assert refused.status_code == 409
    assert "is used by deployment(s) ['chat2']" in refused.json()["error"]["message"]


# The catalogue itself: app.management_resources.KINDS drives the routes.

EXISTING = {
    "deployment": ("gpt-demo",),
    "content_filter": ("default",),
    "blocklist": ("demo-blocklist",),
    "blocklist_item": ("demo-blocklist", "demo-blocklist-0"),
}


def _url(kind, ids) -> str:
    path = kind.path
    for param, value in zip(kind.params, ids, strict=True):
        path = path.replace("{" + param + "}", value)
    return f"{M}/{path}"


@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
def test_every_kind_serves_its_declared_fields_at_its_declared_path(client, kind):
    response = client.get(_url(kind, EXISTING[kind.name]), headers=ADMIN_HEADERS)
    assert response.status_code == 200
    identity = "name" if kind.name != "blocklist_item" else "item_id"
    assert set(response.json()) == kind.fields | {identity}


@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
def test_every_kind_has_the_same_guards(client, kind):
    url = _url(kind, EXISTING[kind.name])
    assert client.get(url).status_code == 401
    assert client.put(url, json={"bogus": 1}, headers=ADMIN_HEADERS).status_code == 422
    assert client.put(url, json=[], headers=ADMIN_HEADERS).status_code == 422
    missing = _url(kind, (*EXISTING[kind.name][:-1], "no-such-thing"))
    assert client.get(missing, headers=ADMIN_HEADERS).status_code == 404
    assert client.delete(missing, headers=ADMIN_HEADERS).status_code == 404


# A resource of each kind that something else still names, and the URL of the
# thing naming it. None: nothing can refer to a resource of that kind.
IN_USE: dict[str, tuple[str, str] | None] = {
    "deployment": (f"{M}/deployments/text-embedding-demo", f"{M}/deployments/gpt-demo"),
    "content_filter": (f"{M}/content-filters/in-use", f"{M}/deployments/filtered"),
    "blocklist": (f"{M}/blocklists/demo-blocklist", f"{M}/content-filters/default"),
    "blocklist_item": None,
}


@pytest.mark.contract("MGMT-REFERENCE-CONFLICTS")
@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.name)
def test_every_kind_refuses_to_delete_a_resource_in_use(make_client, kind):
    """The behaviour the delete rule in test_architecture.py only approximates.

    A new kind fails here until it says what can refer to it.
    """
    assert set(IN_USE) == {known.name for known in KINDS}
    case = IN_USE[kind.name]
    if case is None:
        return
    resource, referrer = case
    config = base_config()
    config["content_filters"].append({"name": "in-use"})
    config["deployments"].append({"name": "filtered", "model": "m", "kind": "chat", "content_filter": "in-use"})
    client = make_client(config)
    before = client.get(referrer, headers=ADMIN_HEADERS).json()

    refused = client.delete(resource, headers=ADMIN_HEADERS)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "Conflict"
    assert client.get(resource, headers=ADMIN_HEADERS).status_code == 200
    assert client.get(referrer, headers=ADMIN_HEADERS).json() == before
