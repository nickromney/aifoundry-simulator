"""Writable management resources: deployments, content filters, blocklists.

Each resource has one URL that takes PUT, GET and DELETE (ADR 0002). A PUT
body is one entry of the config file's list for that resource, parsed by the
same functions, and replaces the whole resource. Writes change the loaded
state in place; they are process-local and lost when the app is recreated.

Every write is validated against the state it would produce with the
startup reference rules, and applied only if that passes, so the loaded
state stays as valid as a config file the simulator would accept.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from app import blocklists
from app.blocklists import BlocklistError, ItemDraft
from app.config import (
    CATEGORIES,
    Blocklist,
    BlocklistItem,
    ConfigError,
    ContentFilterPolicy,
    Deployment,
    FoundryConfig,
    SemanticCacheSettings,
    parse_blocklist_item,
    parse_content_filter,
    parse_deployment,
    referrers,
    validate_references,
)
from app.state import AppState

DEPLOYMENT_FIELDS = frozenset({"model", "kind", "content_filter", "latency_ms", "dimensions", "semantic_cache"})
CONTENT_FILTER_FIELDS = frozenset({"categories", "prompt_shield", "blocklists", "output_filter"})
BLOCKLIST_FIELDS = frozenset({"description"})
BUILT_IN_FILTER = "default"
BLOCKLIST_ITEM_FIELDS = frozenset({"text", "is_regex", "description"})


class ManagementError(Exception):
    """A request the management API refuses, with its HTTP status."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _not_found(kind: str, name: str) -> ManagementError:
    return ManagementError(404, "NotFound", f"{kind} '{name}' was not found.")


def _check_body(body: Any, allowed: frozenset[str], identity: tuple[str, str]) -> dict[str, Any]:
    """Reject a non-object or unknown fields; drop the path identifier if it matches.

    ``identity`` is (field, value): the body may repeat the URL's identifier,
    as a GET returns it, but may not contradict it.
    """
    if not isinstance(body, dict):
        raise ManagementError(422, "InvalidRequestBody", "The request body must be a JSON object.")
    field, value = identity
    body = dict(body)
    if field in body:
        if body.pop(field) != value:
            raise ManagementError(422, "InvalidRequestBody", f"'{field}' in the body must match the URL ('{value}').")
    unknown = set(body) - allowed
    if unknown:
        raise ManagementError(
            422,
            "InvalidRequestBody",
            f"Unknown field(s) {sorted(unknown)}; expected some of {sorted(allowed)}.",
        )
    return body


def _validated(candidate: FoundryConfig, *, status: int) -> None:
    try:
        validate_references(candidate)
    except ConfigError as exc:
        raise ManagementError(status, "Conflict" if status == 409 else "InvalidReference", str(exc)) from exc


ROOT_CACHE = "root semantic_cache"


def _refuse_if_in_use(config: FoundryConfig, kind: str, label: str, user_label: str, name: str) -> None:
    """409 with the same wording for every resource kind: '<label> is used by <user_label>(s) [...]'."""
    users = referrers(config, kind, name)
    names = [user for user in users if user != ROOT_CACHE]
    parts = []
    if names:
        parts.append(f"{user_label}(s) {names}")
    if ROOT_CACHE in users:
        parts.append("the root semantic_cache defaults")
    if parts:
        raise ManagementError(409, "Conflict", f"{label} '{name}' is used by {' and by '.join(parts)}.")


def _parse(parser: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return parser(*args, **kwargs)
    except ConfigError as exc:
        raise ManagementError(422, "InvalidRequestBody", str(exc)) from exc


# Serialization. Each payload is a body a PUT accepts unchanged.


def _cache_payload(cache: SemanticCacheSettings) -> dict[str, Any]:
    return {
        "enabled": cache.enabled,
        "score_threshold": cache.score_threshold,
        "ttl_seconds": cache.ttl_seconds,
        "max_entries": cache.max_entries,
        "embeddings_deployment": cache.embeddings_deployment,
    }


def deployment_payload(deployment: Deployment) -> dict[str, Any]:
    return {
        "name": deployment.name,
        "model": deployment.model,
        "kind": deployment.kind,
        "content_filter": deployment.content_filter,
        "latency_ms": deployment.latency_ms,
        "dimensions": deployment.dimensions,
        "semantic_cache": None if deployment.semantic_cache is None else _cache_payload(deployment.semantic_cache),
    }


def content_filter_payload(policy: ContentFilterPolicy) -> dict[str, Any]:
    return {
        "name": policy.name,
        "categories": {category: policy.categories.get(category, "medium") for category in CATEGORIES},
        "prompt_shield": policy.prompt_shield,
        "blocklists": list(policy.blocklists),
        "output_filter": policy.output_filter,
    }


def blocklist_payload(blocklist: Blocklist) -> dict[str, Any]:
    return {"name": blocklist.name, "description": blocklist.description}


def item_payload(item: BlocklistItem) -> dict[str, Any]:
    return {"item_id": item.item_id, "text": item.text, "is_regex": item.is_regex, "description": item.description}


# Deployments.


def get_deployment(state: AppState, name: str) -> dict[str, Any]:
    deployment = state.config.deployments.get(name)
    if deployment is None:
        raise _not_found("Deployment", name)
    return deployment_payload(deployment)


def put_deployment(state: AppState, name: str, body: Any) -> tuple[int, dict[str, Any]]:
    fields = _check_body(body, DEPLOYMENT_FIELDS, ("name", name))
    deployment = _parse(parse_deployment, {**fields, "name": name}, f"deployment '{name}'", state.config.semantic_cache)
    deployments = {**state.config.deployments, name: deployment}
    _validated(dataclasses.replace(state.config, deployments=deployments), status=422)
    created = name not in state.config.deployments
    state.config.deployments[name] = deployment
    state.semantic_cache.flush()
    return (201 if created else 200), deployment_payload(deployment)


def delete_deployment(state: AppState, name: str) -> None:
    if name not in state.config.deployments:
        raise _not_found("Deployment", name)
    _refuse_if_in_use(state.config, "deployment", "Deployment", "deployment", name)
    deployments = {key: value for key, value in state.config.deployments.items() if key != name}
    _validated(dataclasses.replace(state.config, deployments=deployments), status=409)
    del state.config.deployments[name]
    state.semantic_cache.flush()


# Content filters.


def get_content_filter(state: AppState, name: str) -> dict[str, Any]:
    policy = state.config.content_filters.get(name)
    if policy is None:
        raise _not_found("Content filter", name)
    return content_filter_payload(policy)


def put_content_filter(state: AppState, name: str, body: Any) -> tuple[int, dict[str, Any]]:
    fields = _check_body(body, CONTENT_FILTER_FIELDS, ("name", name))
    parsed = _parse(parse_content_filter, {**fields, "name": name}, f"content filter '{name}'")
    # Store every category, so a GET shows the level each one applies.
    categories = {category: parsed.categories.get(category, "medium") for category in CATEGORIES}
    policy = dataclasses.replace(parsed, categories=categories)
    content_filters = {**state.config.content_filters, name: policy}
    _validated(dataclasses.replace(state.config, content_filters=content_filters), status=422)
    created = name not in state.config.content_filters
    state.config.content_filters[name] = policy
    return (201 if created else 200), content_filter_payload(policy)


def delete_content_filter(state: AppState, name: str) -> None:
    if name not in state.config.content_filters:
        raise _not_found("Content filter", name)
    if name == BUILT_IN_FILTER:
        raise ManagementError(
            409,
            "Conflict",
            f"Content filter '{name}' is built in: a deployment that omits content_filter uses it, "
            "so it cannot be deleted. PUT it to replace its settings.",
        )
    _refuse_if_in_use(state.config, "content_filter", "Content filter", "deployment", name)
    del state.config.content_filters[name]


# Blocklists. app.blocklists owns the rules; this is its config-file-shaped
# surface. No size limits apply here (docs/CONTENT-SAFETY.md).


def _blocklist_error(exc: BlocklistError) -> ManagementError:
    if exc.reason == blocklists.NOT_FOUND:
        return _not_found("Blocklist", exc.name)
    if exc.reason == blocklists.ITEM_NOT_FOUND:
        return _not_found("Blocklist item", exc.name)
    if exc.reason == blocklists.IN_USE:
        return ManagementError(409, "Conflict", f"Blocklist '{exc.name}' is used by content filter(s) {exc.detail}.")
    return ManagementError(422, "InvalidRequestBody", f"blocklist '{exc.name}': {exc.reason} ({exc.detail})")


def _blocklists(action: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return action(*args, **kwargs)
    except BlocklistError as exc:
        raise _blocklist_error(exc) from exc


def get_blocklist(state: AppState, name: str) -> dict[str, Any]:
    return blocklist_payload(_blocklists(state.blocklists.get, name))


def put_blocklist(state: AppState, name: str, body: Any) -> tuple[int, dict[str, Any]]:
    """Create a blocklist or replace its description. Its items are kept: they are resources of their own."""
    fields = _check_body(body, BLOCKLIST_FIELDS, ("name", name))
    description = fields.get("description", "")
    if not isinstance(description, str):
        raise ManagementError(422, "InvalidRequestBody", f"blocklist '{name}': description must be a string")
    blocklist, created = _blocklists(state.blocklists.put, name, description)
    return (201 if created else 200), blocklist_payload(blocklist)


def delete_blocklist(state: AppState, name: str) -> None:
    _blocklists(state.blocklists.delete, name)


def get_blocklist_item(state: AppState, name: str, item_id: str) -> dict[str, Any]:
    return item_payload(_blocklists(state.blocklists.get_item, name, item_id))


def put_blocklist_item(state: AppState, name: str, item_id: str, body: Any) -> tuple[int, dict[str, Any]]:
    _blocklists(state.blocklists.get, name)  # a missing blocklist is 404 before the body is read
    fields = _check_body(body, BLOCKLIST_ITEM_FIELDS, ("item_id", item_id))
    parsed = _parse(parse_blocklist_item, fields, f"blocklist item '{name}/{item_id}'", item_id=item_id)
    draft = ItemDraft(text=parsed.text, is_regex=parsed.is_regex, description=parsed.description, item_id=item_id)
    [(item, created)] = _blocklists(state.blocklists.put_items, name, [draft])
    return (201 if created else 200), item_payload(item)


def delete_blocklist_item(state: AppState, name: str, item_id: str) -> None:
    _blocklists(state.blocklists.delete_item, name, item_id)
