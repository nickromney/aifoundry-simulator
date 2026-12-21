"""Azure AI Content Safety service surface.

Implements the text endpoints the APIM ``llm-content-safety`` policy and the
Content Safety SDKs call: ``text:analyze``, ``text:shieldPrompt``, and text
blocklist management. Paths, payload shapes, and the ``api-version``
requirement follow the 2024-09-01 REST surface.
"""

from __future__ import annotations

import functools
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app import blocklists, errors, json_body, wire
from app.auth import authorize
from app.blocklists import AZURE_LIMITS, BlocklistError, ItemDraft
from app.config import Blocklist, BlocklistItem
from app.content_safety import (
    AZURE_CATEGORY_NAMES,
    analyze_text,
    detect_jailbreak,
    match_blocklists,
    to_four_level,
)
from app.query import parse_limit
from app.routing import RouteTable
from app.state import AppState

router = RouteTable(prefix="/contentsafety", finish=functools.partial(wire.name_service, numbered=False))

# The only way to get a detection: there is no corpus of protected text here.
PROTECTED_MATERIAL_TRIGGER = "[simulate:protected-material]"

MAX_TEXT_LENGTH = 10_000
# Live refused 2023-04-30-preview.
EARLIEST_API_VERSION = "2023-10-01"
# The reference types the item list's paging options as int32.
MAX_INT32 = 2**31 - 1


def _state(request: Request) -> AppState:
    return request.app.state.foundry


async def _gates(request: Request) -> JSONResponse | None:
    state = _state(request)
    failure = await authorize(request, state.config, state.jwks, "content_safety", subscription_key_header=True)
    if failure is not None and failure.kind != "key":
        return errors.content_safety_error(401, failure.code, failure.message)
    if failure is not None:
        return errors.content_safety_error(
            401,
            "Unauthorized",
            "Access denied due to invalid subscription key. Provide a valid key in the "
            "'Ocp-Apim-Subscription-Key' header (or 'api-key' / 'Authorization: Bearer').",
        )
    if errors.api_version_unserved(request.query_params.get("api-version"), EARLIEST_API_VERSION):
        return errors.resource_not_found()
    return None


async def _json_body(request: Request) -> dict[str, Any] | JSONResponse:
    try:
        body = await json_body.read(request)
    except Exception:
        return _invalid("Request body must be valid JSON.")
    if not isinstance(body, dict):
        return _invalid("Request body must be a JSON object.")
    return body


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _check_analyze_options(body: dict[str, Any]) -> JSONResponse | None:
    """Refuse a text, a category list or an output type the analyze call does not take."""
    text = body.get("text")
    if not isinstance(text, str) or text == "":
        return _invalid("'text' is required and must be a string.")
    if len(text) > MAX_TEXT_LENGTH:
        return _invalid(f"'text' must be at most {MAX_TEXT_LENGTH} characters.")
    categories = body.get("categories")
    if categories is not None and not _string_list(categories):
        return _invalid("'categories' must be a list of strings.")
    known = {name.lower() for name in AZURE_CATEGORY_NAMES.values()}
    unknown = next((item for item in categories or [] if item.lower() not in known), None)
    if unknown is not None:
        return _invalid(f"Unknown category '{unknown}'. Expected one of Hate, SelfHarm, Sexual, Violence.")
    if body.get("outputType", "FourSeverityLevels") not in ("FourSeverityLevels", "EightSeverityLevels"):
        return _invalid("'outputType' must be 'FourSeverityLevels' or 'EightSeverityLevels'.")
    return None


def _selected_blocklists(state: AppState, body: dict[str, Any]) -> list[Blocklist] | JSONResponse:
    blocklist_names = body.get("blocklistNames", [])
    if not _string_list(blocklist_names):
        return _invalid("'blocklistNames' must be a list of strings.")
    selected: list[Blocklist] = []
    for name in blocklist_names:
        blocklist = state.blocklists.find(name)
        if blocklist is None:
            return errors.content_safety_error(404, "NotFound", f"Blocklist '{name}' was not found.")
        selected.append(blocklist)
    if not isinstance(body.get("haltOnBlocklistHit", False), bool):
        return _invalid("'haltOnBlocklistHit' must be a boolean.")
    return selected


@router.post("/text:analyze")
async def analyze(request: Request) -> Response:
    if (gate := await _gates(request)) is not None:
        return gate
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    state = _state(request)
    if (refused := _check_analyze_options(body)) is not None:
        return refused
    selected = _selected_blocklists(state, body)
    if isinstance(selected, JSONResponse):
        return selected
    text: str = body["text"]
    categories = body.get("categories")
    output_type = body.get("outputType", "FourSeverityLevels")
    halt_on_blocklist_hit = body.get("haltOnBlocklistHit", False)

    state.safety_stats.record_analyze()
    matches = match_blocklists(text, selected)
    blocklists_match = [
        {
            "blocklistName": match.blocklist_name,
            "blocklistItemId": match.item_id,
            "blocklistItemText": match.item_text,
        }
        for match in matches
    ]
    if matches and halt_on_blocklist_hit:
        return JSONResponse(content={"blocklistsMatch": blocklists_match, "categoriesAnalysis": []})

    analyses = analyze_text(text, state.config, categories=categories)
    categories_analysis = [
        {
            "category": AZURE_CATEGORY_NAMES[analysis.category],
            "severity": analysis.severity if output_type == "EightSeverityLevels" else to_four_level(analysis.severity),
        }
        for analysis in analyses.values()
    ]
    return JSONResponse(content={"blocklistsMatch": blocklists_match, "categoriesAnalysis": categories_analysis})


@router.post("/text:shieldPrompt")
async def shield_prompt(request: Request) -> Response:
    if (gate := await _gates(request)) is not None:
        return gate
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    state = _state(request)
    user_prompt = body.get("userPrompt")
    documents = body.get("documents", [])
    if user_prompt is not None and not isinstance(user_prompt, str):
        return _invalid("'userPrompt' must be a string.")
    if not isinstance(documents, list) or not all(isinstance(item, str) for item in documents):
        return _invalid("'documents' must be a list of strings.")
    if user_prompt is None and not documents:
        return _invalid("Provide 'userPrompt' and/or 'documents' to analyze.")
    prompt_attack = detect_jailbreak(user_prompt, state.config) if user_prompt is not None else False
    documents_analysis = [{"attackDetected": detect_jailbreak(document, state.config)} for document in documents]
    state.safety_stats.record_shield(prompt_attack or any(item["attackDetected"] for item in documents_analysis))
    payload: dict[str, Any] = {"documentsAnalysis": documents_analysis}
    if user_prompt is not None:
        payload["userPromptAnalysis"] = {"attackDetected": prompt_attack}
    return JSONResponse(content=payload)


@router.post("/text:detectProtectedMaterial")
async def detect_protected_material(request: Request) -> Response:
    if (gate := await _gates(request)) is not None:
        return gate
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    text = body.get("text")
    if not isinstance(text, str) or text == "":
        return _invalid("'text' is required and must be a string.")
    state = _state(request)
    detected = state.config.simulation_triggers and PROTECTED_MATERIAL_TRIGGER in text.lower()
    return JSONResponse(content={"protectedMaterialAnalysis": {"detected": detected}})


# --- Blocklist management -------------------------------------------------
# app.blocklists owns the rules; this is its Azure-wire-shaped surface. It
# parses the wire body, applies AZURE_LIMITS, and words refusals for Azure.


def _blocklist_summary(blocklist: Blocklist) -> dict[str, str]:
    return {"blocklistName": blocklist.name, "description": blocklist.description}


def _item_payload(item: BlocklistItem) -> dict[str, Any]:
    return {
        "blocklistItemId": item.item_id,
        "description": item.description,
        "text": item.text,
        "isRegex": item.is_regex,
    }


def _invalid(message: str) -> JSONResponse:
    return errors.content_safety_error(400, "InvalidRequestBody", message)


def _blocklist_error(exc: BlocklistError) -> JSONResponse:
    reason, name, detail = exc.reason, exc.name, exc.detail
    if reason == blocklists.NOT_FOUND:
        return errors.content_safety_error(404, "NotFound", f"Blocklist '{name}' was not found.")
    if reason == blocklists.ITEM_NOT_FOUND:
        return errors.content_safety_error(404, "NotFound", f"Blocklist item '{name}' was not found.")
    if reason == blocklists.IN_USE:
        return errors.content_safety_error(
            409,
            "Conflict",
            f"Blocklist '{name}' is referenced by content filter(s) {detail}; "
            "remove the reference first (PUT /foundry/management/content-filters/{name}, or the config file).",
        )
    messages = {
        blocklists.NAME_INVALID: f"'blocklistName' must be 1-{detail} characters of [0-9A-Za-z._~-].",
        blocklists.DESCRIPTION_TOO_LONG: f"'description' must be at most {detail} characters.",
        blocklists.TOO_MANY_ITEMS: f"You can add or update at most {detail} blocklistItems in one request.",
        blocklists.TEXT_TOO_LONG: f"Blocklist item 'text' must be at most {detail} characters.",
        blocklists.ITEM_ID_TOO_LONG: f"'blocklistItemId' must be at most {detail} characters.",
        blocklists.DUPLICATE_ITEM_ID: "'blocklistItemId' values must be unique.",
        blocklists.INVALID_REGEX: f"Invalid regular expression: {detail}",
    }
    return _invalid(messages[reason])


def _item_draft(item_raw: Any) -> ItemDraft | JSONResponse:
    """Check one wire item's shape and types; app.blocklists checks the rest."""
    if not isinstance(item_raw, dict):
        return _invalid("Each blocklist item must be an object.")
    unknown_fields = set(item_raw) - {"blocklistItemId", "description", "isRegex", "text"}
    if unknown_fields:
        return _invalid(f"Unsupported blocklist item field(s): {', '.join(sorted(unknown_fields))}.")
    text = item_raw.get("text")
    if not isinstance(text, str) or text == "":
        return _invalid("Each blocklist item must have a non-empty string 'text'.")
    item_id = item_raw.get("blocklistItemId")
    if item_id is not None and (not isinstance(item_id, str) or item_id == ""):
        return _invalid("'blocklistItemId' must be a non-empty string.")
    is_regex = item_raw.get("isRegex", False)
    if not isinstance(is_regex, bool):
        return _invalid("'isRegex' must be a boolean.")
    description = item_raw.get("description", "")
    if not isinstance(description, str):
        return _invalid("'description' must be a string.")
    return ItemDraft(text=text, is_regex=is_regex, description=description, item_id=item_id)


@router.post("/text/blocklists/{name}:addOrUpdateBlocklistItems")
async def add_or_update_blocklist_items(request: Request) -> Response:
    name = request.path_params["name"]
    if (gate := await _gates(request)) is not None:
        return gate
    store = _state(request).blocklists
    if store.find(name) is None:
        return _blocklist_error(BlocklistError(blocklists.NOT_FOUND, name=name))
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    items_raw = body.get("blocklistItems")
    if not isinstance(items_raw, list) or not items_raw:
        return _invalid("'blocklistItems' is required and must be a non-empty list.")
    drafts: list[ItemDraft] = []
    for item_raw in items_raw:
        draft = _item_draft(item_raw)
        if isinstance(draft, JSONResponse):
            return draft
        drafts.append(draft)
    try:
        stored = store.put_items(name, drafts, limits=AZURE_LIMITS)
    except BlocklistError as exc:
        return _blocklist_error(exc)
    return JSONResponse(content={"blocklistItems": [_item_payload(item) for item, _created in stored]})


@router.post("/text/blocklists/{name}:removeBlocklistItems")
async def remove_blocklist_items(request: Request) -> Response:
    name = request.path_params["name"]
    if (gate := await _gates(request)) is not None:
        return gate
    store = _state(request).blocklists
    if store.find(name) is None:
        return _blocklist_error(BlocklistError(blocklists.NOT_FOUND, name=name))
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    item_ids = body.get("blocklistItemIds")
    if not isinstance(item_ids, list) or not all(isinstance(item, str) for item in item_ids):
        return _invalid("'blocklistItemIds' must be a list of strings.")
    try:
        store.remove_items(name, item_ids)
    except BlocklistError as exc:
        # Deleted while the body was read: the 404 it would have had a moment earlier.
        return _blocklist_error(exc)
    return Response(status_code=204)


def _paging(request: Request) -> dict[str, int] | JSONResponse:
    """``top``, ``skip`` and ``maxpagesize``, those the caller sent."""
    found: dict[str, int] = {}
    for option, minimum in (("top", 0), ("skip", 0), ("maxpagesize", 1)):
        raw = request.query_params.get(option)
        if raw is None:
            continue
        value = parse_limit(raw, MAX_INT32, minimum=minimum)
        if value is None:
            return errors.content_safety_error(
                400, "InvalidRequestParameter", f"'{option}' must be a whole number from {minimum} to {MAX_INT32}."
            )
        found[option] = value
    return found


@router.get("/text/blocklists/{name}/blocklistItems")
async def list_blocklist_items(request: Request) -> Response:
    """The items after ``skip``, ``top`` of them in all, with a ``nextLink`` when ``maxpagesize`` splits them."""
    name = request.path_params["name"]
    if (gate := await _gates(request)) is not None:
        return gate
    try:
        blocklist = _state(request).blocklists.get(name)
    except BlocklistError as exc:
        return _blocklist_error(exc)
    paging = _paging(request)
    if isinstance(paging, JSONResponse):
        return paging
    skip = paging.get("skip", 0)
    wanted = blocklist.items[skip:][: paging.get("top")]
    page = wanted[: paging.get("maxpagesize")]
    content: dict[str, Any] = {"value": [_item_payload(item) for item in page]}
    if len(page) < len(wanted):
        onward = {"skip": skip + len(page)}
        if "top" in paging:
            onward["top"] = paging["top"] - len(page)
        content["nextLink"] = str(request.url.include_query_params(**onward))
    return JSONResponse(content=content)


@router.get("/text/blocklists/{name}/blocklistItems/{item_id}")
async def get_blocklist_item(request: Request) -> Response:
    if (gate := await _gates(request)) is not None:
        return gate
    try:
        item = _state(request).blocklists.get_item(request.path_params["name"], request.path_params["item_id"])
    except BlocklistError as exc:
        return _blocklist_error(exc)
    return JSONResponse(content=_item_payload(item))


@router.get("/text/blocklists")
async def list_blocklists(request: Request) -> Response:
    if (gate := await _gates(request)) is not None:
        return gate
    store = _state(request).blocklists
    return JSONResponse(content={"value": [_blocklist_summary(blocklist) for blocklist in store.all()]})


@router.get("/text/blocklists/{name}")
async def get_blocklist(request: Request) -> Response:
    name = request.path_params["name"]
    if (gate := await _gates(request)) is not None:
        return gate
    try:
        blocklist = _state(request).blocklists.get(name)
    except BlocklistError as exc:
        return _blocklist_error(exc)
    return JSONResponse(content=_blocklist_summary(blocklist))


@router.patch("/text/blocklists/{name}")
async def create_or_update_blocklist(request: Request) -> Response:
    name = request.path_params["name"]
    if (gate := await _gates(request)) is not None:
        return gate
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    description = body.get("description", "")
    if not isinstance(description, str):
        return _invalid("'description' must be a string.")
    try:
        blocklist, created = _state(request).blocklists.put(name, description, limits=AZURE_LIMITS)
    except BlocklistError as exc:
        return _blocklist_error(exc)
    return JSONResponse(status_code=201 if created else 200, content=_blocklist_summary(blocklist))


@router.delete("/text/blocklists/{name}")
async def delete_blocklist(request: Request) -> Response:
    name = request.path_params["name"]
    if (gate := await _gates(request)) is not None:
        return gate
    try:
        _state(request).blocklists.delete(name)
    except BlocklistError as exc:
        return _blocklist_error(exc)
    return Response(status_code=204)
