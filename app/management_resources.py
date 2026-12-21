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
from collections.abc import Callable
from dataclasses import dataclass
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

BUILT_IN_FILTER = "default"

Ids = tuple[str, ...]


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


def cache_payload(cache: SemanticCacheSettings) -> dict[str, Any]:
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
        "tokens_per_minute": deployment.tokens_per_minute,
        "requests_per_minute": deployment.requests_per_minute,
        "request_window_seconds": deployment.request_window_seconds,
        "sku": deployment.sku,
        "model_version": deployment.model_version,
        "version_upgrade_option": deployment.version_upgrade_option,
        "semantic_cache": None if deployment.semantic_cache is None else cache_payload(deployment.semantic_cache),
    }


def content_filter_payload(policy: ContentFilterPolicy) -> dict[str, Any]:
    return {
        "name": policy.name,
        "categories": {category: policy.categories.get(category, "medium") for category in CATEGORIES},
        "prompt_shield": policy.prompt_shield,
        "blocklists": list(policy.blocklists),
        "output_filter": policy.output_filter,
        "output_categories": dict(policy.output_categories),
        "prompt_shield_blocking": policy.prompt_shield_blocking,
        "output_blocklists": list(policy.output_blocklists),
        "annotate_blocklists": list(policy.annotate_blocklists),
    }


def blocklist_payload(blocklist: Blocklist) -> dict[str, Any]:
    return {"name": blocklist.name, "description": blocklist.description}


def item_payload(item: BlocklistItem) -> dict[str, Any]:
    return {"item_id": item.item_id, "text": item.text, "is_regex": item.is_regex, "description": item.description}


# One trio per kind: load the stored object, store a checked body, remove.
# ``ids`` are the URL's path parameters in order. Everything the kinds share
# (body checks, statuses, payloads) is in ``get``, ``put`` and ``delete`` below.


def _load_deployment(state: AppState, ids: Ids) -> Deployment:
    (name,) = ids
    deployment = state.config.deployments.get(name)
    if deployment is None:
        raise _not_found("Deployment", name)
    return deployment


def _store_deployment(state: AppState, ids: Ids, fields: dict[str, Any]) -> tuple[Deployment, bool]:
    (name,) = ids
    deployment = _parse(parse_deployment, {**fields, "name": name}, f"deployment '{name}'", state.config.semantic_cache)
    deployments = {**state.config.deployments, name: deployment}
    _validated(dataclasses.replace(state.config, deployments=deployments), status=422)
    created = name not in state.config.deployments
    state.config.deployments[name] = deployment
    state.semantic_cache.flush()
    return deployment, created


def _remove_deployment(state: AppState, ids: Ids) -> None:
    (name,) = ids
    _load_deployment(state, ids)
    _refuse_if_in_use(state.config, "deployment", "Deployment", "deployment", name)
    # A rule set is refused when it names a deployment that is not loaded, so none is left naming one.
    if rules := state.faults.naming(name):
        raise ManagementError(409, "Conflict", f"Deployment '{name}' is used by fault rule(s) {rules}.")
    deployments = {key: value for key, value in state.config.deployments.items() if key != name}
    _validated(dataclasses.replace(state.config, deployments=deployments), status=409)
    del state.config.deployments[name]
    state.semantic_cache.flush()


def _load_content_filter(state: AppState, ids: Ids) -> ContentFilterPolicy:
    (name,) = ids
    policy = state.config.content_filters.get(name)
    if policy is None:
        raise _not_found("Content filter", name)
    return policy


def _store_content_filter(state: AppState, ids: Ids, fields: dict[str, Any]) -> tuple[ContentFilterPolicy, bool]:
    (name,) = ids
    parsed = _parse(parse_content_filter, {**fields, "name": name}, f"content filter '{name}'")
    # Store every category, so a GET shows the level each one applies.
    categories = {category: parsed.categories.get(category, "medium") for category in CATEGORIES}
    policy = dataclasses.replace(parsed, categories=categories)
    content_filters = {**state.config.content_filters, name: policy}
    _validated(dataclasses.replace(state.config, content_filters=content_filters), status=422)
    created = name not in state.config.content_filters
    state.config.content_filters[name] = policy
    # A cached answer was filtered under the old policy, and a request in
    # flight must not store one: the same flush a deployment write makes.
    state.semantic_cache.flush()
    return policy, created


def _remove_content_filter(state: AppState, ids: Ids) -> None:
    (name,) = ids
    _load_content_filter(state, ids)
    if name == BUILT_IN_FILTER:
        raise ManagementError(
            409,
            "Conflict",
            f"Content filter '{name}' is built in: a deployment that omits content_filter uses it, "
            "so it cannot be deleted. PUT it to replace its settings.",
        )
    _refuse_if_in_use(state.config, "content_filter", "Content filter", "deployment", name)
    # No flush: only a filter no deployment uses can be deleted, so no cached
    # answer was filtered under it.
    del state.config.content_filters[name]


# Blocklists and their items. app.blocklists owns the rules; these are its
# config-file-shaped surface. No size limits apply here (docs/CONTENT-SAFETY.md).
# Item writes flush the semantic cache inside ``Blocklists``, which the
# Content Safety surface shares.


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


def _load_blocklist(state: AppState, ids: Ids) -> Blocklist:
    return _blocklists(state.blocklists.get, *ids)


def _store_blocklist(state: AppState, ids: Ids, fields: dict[str, Any]) -> tuple[Blocklist, bool]:
    """Create a blocklist or replace its description. Its items are kept: they are resources of their own."""
    (name,) = ids
    description = fields.get("description", "")
    if not isinstance(description, str):
        raise ManagementError(422, "InvalidRequestBody", f"blocklist '{name}': description must be a string")
    return _blocklists(state.blocklists.put, name, description)


def _remove_blocklist(state: AppState, ids: Ids) -> None:
    _blocklists(state.blocklists.delete, *ids)


def _load_blocklist_item(state: AppState, ids: Ids) -> BlocklistItem:
    return _blocklists(state.blocklists.get_item, *ids)


def _store_blocklist_item(state: AppState, ids: Ids, fields: dict[str, Any]) -> tuple[BlocklistItem, bool]:
    name, item_id = ids
    parsed = _parse(parse_blocklist_item, fields, f"blocklist item '{name}/{item_id}'", item_id=item_id)
    draft = ItemDraft(text=parsed.text, is_regex=parsed.is_regex, description=parsed.description, item_id=item_id)
    [stored] = _blocklists(state.blocklists.put_items, name, [draft])
    return stored


def _remove_blocklist_item(state: AppState, ids: Ids) -> None:
    _blocklists(state.blocklists.delete_item, *ids)


# The catalogue.


@dataclass(frozen=True)
class Kind:
    """One writable resource kind: its URL, its body fields, and how it is stored.

    ``name`` is also the Terraform resource type (``foundrysim_<name>``) and
    ``path`` its URL template under ``/foundry/management/``. The provider's
    catalogue in ``terraform-provider-foundrysim`` is held to the same paths
    and fields through ``contracts/management_resources.json``.
    The last path parameter is the kind's identity: a body may repeat it, as
    a GET returns it, but may not contradict it.
    """

    name: str
    path: str
    fields: frozenset[str]
    load: Callable[[AppState, Ids], Any]
    store: Callable[[AppState, Ids, dict[str, Any]], tuple[Any, bool]]
    remove: Callable[[AppState, Ids], None]
    payload: Callable[[Any], dict[str, Any]]
    # Looked up before a PUT body is read, so a missing parent is 404 rather than 422.
    parent: Callable[[AppState, Ids], Any] | None = None

    @property
    def params(self) -> tuple[str, ...]:
        return tuple(segment[1:-1] for segment in self.path.split("/") if segment.startswith("{"))


KINDS: tuple[Kind, ...] = (
    Kind(
        name="deployment",
        path="deployments/{name}",
        fields=frozenset(
            {
                "model",
                "kind",
                "content_filter",
                "latency_ms",
                "dimensions",
                "tokens_per_minute",
                "requests_per_minute",
                "request_window_seconds",
                "sku",
                "model_version",
                "version_upgrade_option",
                "semantic_cache",
            }
        ),
        load=_load_deployment,
        store=_store_deployment,
        remove=_remove_deployment,
        payload=deployment_payload,
    ),
    Kind(
        name="content_filter",
        path="content-filters/{name}",
        fields=frozenset(
            {
                "categories",
                "prompt_shield",
                "blocklists",
                "output_filter",
                "output_categories",
                "prompt_shield_blocking",
                "output_blocklists",
                "annotate_blocklists",
            }
        ),
        load=_load_content_filter,
        store=_store_content_filter,
        remove=_remove_content_filter,
        payload=content_filter_payload,
    ),
    Kind(
        name="blocklist",
        path="blocklists/{name}",
        fields=frozenset({"description"}),
        load=_load_blocklist,
        store=_store_blocklist,
        remove=_remove_blocklist,
        payload=blocklist_payload,
    ),
    Kind(
        name="blocklist_item",
        path="blocklists/{blocklist_name}/items/{item_id}",
        fields=frozenset({"text", "is_regex", "description"}),
        load=_load_blocklist_item,
        store=_store_blocklist_item,
        remove=_remove_blocklist_item,
        payload=item_payload,
        parent=lambda state, ids: _load_blocklist(state, ids[:1]),
    ),
)


# The three verbs every kind shares. Each raises ManagementError on refusal.


def get(state: AppState, kind: Kind, ids: Ids) -> dict[str, Any]:
    return kind.payload(kind.load(state, ids))


def put(state: AppState, kind: Kind, ids: Ids, body: Any) -> tuple[int, dict[str, Any]]:
    """Create or replace: 201 or 200 with the stored resource, a body a PUT accepts unchanged."""
    if kind.parent is not None:
        kind.parent(state, ids)
    fields = _check_body(body, kind.fields, (kind.params[-1], ids[-1]))
    stored, created = kind.store(state, ids, fields)
    return (201 if created else 200), kind.payload(stored)


def delete(state: AppState, kind: Kind, ids: Ids) -> None:
    kind.remove(state, ids)
