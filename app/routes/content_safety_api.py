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
from app.routing import Refused, RouteTable
from app.state import AppState

# The only way to get a detection: there is no corpus of protected text here.
PROTECTED_MATERIAL_TRIGGER = "[simulate:protected-material]"

MAX_TEXT_LENGTH = 10_000
# Live refused 2023-04-30-preview.
EARLIEST_API_VERSION = "2023-10-01"
# The reference types the item list's paging options as int32.
MAX_INT32 = 2**31 - 1


def _state(request: Request) -> AppState:
    return request.app.state.foundry


async def _gate(request: Request) -> None:
    """Every route's first two checks: the caller's credential, then the api-version."""
    state = _state(request)
    failure = await authorize(request, state.config, state.jwks, "content_safety", subscription_key_header=True)
    if failure is not None and failure.kind != "key":
        raise Refused(errors.content_safety_error(401, failure.code, failure.message))
    if failure is not None:
        raise Refused(
            errors.content_safety_error(
                401,
                "Unauthorized",
                "Access denied due to invalid subscription key. Provide a valid key in the "
                "'Ocp-Apim-Subscription-Key' header (or 'api-key' / 'Authorization: Bearer').",
            )
        )
    if errors.api_version_unserved(request.query_params.get("api-version"), EARLIEST_API_VERSION):
        raise Refused(errors.resource_not_found())


def _invalid(message: str) -> Refused:
    return Refused(errors.content_safety_error(400, "InvalidRequestBody", message))


def _not_found(what: str) -> JSONResponse:
    return errors.content_safety_error(404, "ResourceNotFound", f"{what} was not found.")


def _blocklist_error(exc: BlocklistError) -> Response:
    """A refusal from app.blocklists, worded for Azure."""
    reason, name, detail = exc.reason, exc.name, exc.detail
    if reason == blocklists.NOT_FOUND:
        return _not_found(f"Blocklist '{name}'")
    if reason == blocklists.ITEM_NOT_FOUND:
        return _not_found(f"Blocklist item '{name}'")
    if reason == blocklists.NAME_INVALID:
        return errors.content_safety_error(
            400, "InvalidResourceName", f"'blocklistName' must be 1-{detail} characters of [0-9A-Za-z._~-]."
        )
    if reason == blocklists.IN_USE:
        return errors.content_safety_error(
            409,
            "Conflict",
            f"Blocklist '{name}' is referenced by content filter(s) {detail}; "
            "remove the reference first (PUT /foundry/management/content-filters/{name}, or the config file).",
        )
    messages = {
        blocklists.DESCRIPTION_TOO_LONG: f"'description' must be at most {detail} characters.",
        blocklists.TOO_MANY_ITEMS: f"You can add or update at most {detail} blocklistItems in one request.",
        blocklists.TEXT_TOO_LONG: f"Blocklist item 'text' must be at most {detail} characters.",
        blocklists.ITEM_ID_TOO_LONG: f"'blocklistItemId' must be at most {detail} characters.",
        blocklists.DUPLICATE_ITEM_ID: "'blocklistItemId' values must be unique.",
        blocklists.INVALID_REGEX: f"Invalid regular expression: {detail}",
    }
    return _invalid(messages[reason]).reply


# Every handler runs behind the gate. A check refuses by raising, and a
# BlocklistError a handler lets through is worded here, so handlers hold only
# the checks of their own route and the work.
router = RouteTable(
    prefix="/contentsafety",
    finish=functools.partial(wire.name_service, numbered=False),
    gate=_gate,
    refusals={BlocklistError: _blocklist_error},
)


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await json_body.read(request)
    except Exception:
        raise _invalid("Request body must be valid JSON.") from None
    if not isinstance(body, dict):
        raise _invalid("Request body must be a JSON object.")
    return body


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _check_analyze_options(body: dict[str, Any]) -> None:
    """Refuse a text, a category list or an output type the analyze call does not take."""
    text = body.get("text")
    if not isinstance(text, str) or text == "":
        raise _invalid("'text' is required and must be a string.")
    if len(text) > MAX_TEXT_LENGTH:
        raise _invalid(f"'text' must be at most {MAX_TEXT_LENGTH} characters.")
    categories = body.get("categories")
    if categories is not None and not _string_list(categories):
        raise _invalid("'categories' must be a list of strings.")
    known = {name.lower() for name in AZURE_CATEGORY_NAMES.values()}
    unknown = next((item for item in categories or [] if item.lower() not in known), None)
    if unknown is not None:
        raise _invalid(f"Unknown category '{unknown}'. Expected one of Hate, SelfHarm, Sexual, Violence.")
    if body.get("outputType", "FourSeverityLevels") not in ("FourSeverityLevels", "EightSeverityLevels"):
        raise _invalid("'outputType' must be 'FourSeverityLevels' or 'EightSeverityLevels'.")


def _selected_blocklists(state: AppState, body: dict[str, Any]) -> list[Blocklist]:
    blocklist_names = body.get("blocklistNames", [])
    if not _string_list(blocklist_names):
        raise _invalid("'blocklistNames' must be a list of strings.")
    selected: list[Blocklist] = []
    for name in blocklist_names:
        blocklist = state.blocklists.find(name)
        if blocklist is None:
            raise Refused(_not_found(f"Blocklist '{name}'"))
        selected.append(blocklist)
    if not isinstance(body.get("haltOnBlocklistHit", False), bool):
        raise _invalid("'haltOnBlocklistHit' must be a boolean.")
    return selected


@router.post("/text:analyze")
async def analyze(request: Request) -> Response:
    body = await _json_body(request)
    state = _state(request)
    _check_analyze_options(body)
    selected = _selected_blocklists(state, body)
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
    body = await _json_body(request)
    state = _state(request)
    user_prompt = body.get("userPrompt")
    documents = body.get("documents", [])
    if user_prompt is not None and not isinstance(user_prompt, str):
        raise _invalid("'userPrompt' must be a string.")
    if not isinstance(documents, list) or not all(isinstance(item, str) for item in documents):
        raise _invalid("'documents' must be a list of strings.")
    if user_prompt is None and not documents:
        raise _invalid("Provide 'userPrompt' and/or 'documents' to analyze.")
    prompt_attack = detect_jailbreak(user_prompt, state.config) if user_prompt is not None else False
    documents_analysis = [{"attackDetected": detect_jailbreak(document, state.config)} for document in documents]
    state.safety_stats.record_shield(prompt_attack or any(item["attackDetected"] for item in documents_analysis))
    payload: dict[str, Any] = {"documentsAnalysis": documents_analysis}
    if user_prompt is not None:
        payload["userPromptAnalysis"] = {"attackDetected": prompt_attack}
    return JSONResponse(content=payload)


@router.post("/text:detectProtectedMaterial")
async def detect_protected_material(request: Request) -> Response:
    body = await _json_body(request)
    text = body.get("text")
    if not isinstance(text, str) or text == "":
        raise _invalid("'text' is required and must be a string.")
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


def _item_draft(item_raw: Any) -> ItemDraft:
    """Check one wire item's shape and types; app.blocklists checks the rest."""
    if not isinstance(item_raw, dict):
        raise _invalid("Each blocklist item must be an object.")
    unknown_fields = set(item_raw) - {"blocklistItemId", "description", "isRegex", "text"}
    if unknown_fields:
        raise _invalid(f"Unsupported blocklist item field(s): {', '.join(sorted(unknown_fields))}.")
    text = item_raw.get("text")
    if not isinstance(text, str) or text == "":
        raise _invalid("Each blocklist item must have a non-empty string 'text'.")
    item_id = item_raw.get("blocklistItemId")
    if item_id is not None and (not isinstance(item_id, str) or item_id == ""):
        raise _invalid("'blocklistItemId' must be a non-empty string.")
    is_regex = item_raw.get("isRegex", False)
    if not isinstance(is_regex, bool):
        raise _invalid("'isRegex' must be a boolean.")
    description = item_raw.get("description", "")
    if not isinstance(description, str):
        raise _invalid("'description' must be a string.")
    return ItemDraft(text=text, is_regex=is_regex, description=description, item_id=item_id)


@router.post("/text/blocklists/{name}:addOrUpdateBlocklistItems")
async def add_or_update_blocklist_items(request: Request) -> Response:
    name = request.path_params["name"]
    store = _state(request).blocklists
    if store.find(name) is None:
        raise BlocklistError(blocklists.NOT_FOUND, name=name)
    body = await _json_body(request)
    items_raw = body.get("blocklistItems")
    if not isinstance(items_raw, list) or not items_raw:
        raise _invalid("'blocklistItems' is required and must be a non-empty list.")
    drafts = [_item_draft(item_raw) for item_raw in items_raw]
    stored = store.put_items(name, drafts, limits=AZURE_LIMITS)
    return JSONResponse(content={"blocklistItems": [_item_payload(item) for item, _created in stored]})


@router.post("/text/blocklists/{name}:removeBlocklistItems")
async def remove_blocklist_items(request: Request) -> Response:
    name = request.path_params["name"]
    store = _state(request).blocklists
    if store.find(name) is None:
        raise BlocklistError(blocklists.NOT_FOUND, name=name)
    body = await _json_body(request)
    item_ids = body.get("blocklistItemIds")
    if not isinstance(item_ids, list) or not all(isinstance(item, str) for item in item_ids):
        raise _invalid("'blocklistItemIds' must be a list of strings.")
    # Deleted while the body was read: the 404 it would have had a moment earlier.
    store.remove_items(name, item_ids)
    return Response(status_code=204)


def _paging(request: Request) -> dict[str, int]:
    """``top``, ``skip`` and ``maxpagesize``, those the caller sent."""
    found: dict[str, int] = {}
    for option, minimum in (("top", 0), ("skip", 0), ("maxpagesize", 1)):
        raw = request.query_params.get(option)
        if raw is None:
            continue
        value = parse_limit(raw, MAX_INT32, minimum=minimum)
        if value is None:
            message = f"'{option}' must be a whole number from {minimum} to {MAX_INT32}."
            raise Refused(errors.content_safety_error(400, "InvalidRequestParameter", message))
        found[option] = value
    return found


@router.get("/text/blocklists/{name}/blocklistItems")
async def list_blocklist_items(request: Request) -> Response:
    """The items after ``skip``, ``top`` of them in all, with a ``nextLink`` when ``maxpagesize`` splits them."""
    name = request.path_params["name"]
    blocklist = _state(request).blocklists.get(name)
    paging = _paging(request)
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
    item = _state(request).blocklists.get_item(request.path_params["name"], request.path_params["item_id"])
    return JSONResponse(content=_item_payload(item))


@router.get("/text/blocklists")
async def list_blocklists(request: Request) -> Response:
    store = _state(request).blocklists
    return JSONResponse(content={"value": [_blocklist_summary(blocklist) for blocklist in store.all()]})


@router.get("/text/blocklists/{name}")
async def get_blocklist(request: Request) -> Response:
    name = request.path_params["name"]
    blocklist = _state(request).blocklists.get(name)
    return JSONResponse(content=_blocklist_summary(blocklist))


@router.patch("/text/blocklists/{name}")
async def create_or_update_blocklist(request: Request) -> Response:
    name = request.path_params["name"]
    body = await _json_body(request)
    description = body.get("description", "")
    if not isinstance(description, str):
        raise _invalid("'description' must be a string.")
    # The path names the list. The contract has the name in the body too, so a wrong type there is still refused.
    if not isinstance(body.get("blocklistName", name), str):
        raise _invalid("'blocklistName' must be a string.")
    blocklist, created = _state(request).blocklists.put(name, description, limits=AZURE_LIMITS)
    return JSONResponse(status_code=201 if created else 200, content=_blocklist_summary(blocklist))


@router.delete("/text/blocklists/{name}")
async def delete_blocklist(request: Request) -> Response:
    name = request.path_params["name"]
    _state(request).blocklists.delete(name)
    return Response(status_code=204)
