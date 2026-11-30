"""Azure AI Content Safety service surface.

Implements the text endpoints the APIM ``llm-content-safety`` policy and the
Content Safety SDKs call: ``text:analyze``, ``text:shieldPrompt``, and text
blocklist management. Paths, payload shapes, and the ``api-version``
requirement follow the 2024-09-01 REST surface.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app import errors
from app.auth import authorize
from app.config import Blocklist, BlocklistItem, referrers
from app.content_safety import (
    AZURE_CATEGORY_NAMES,
    analyze_text,
    detect_jailbreak,
    match_blocklists,
    to_four_level,
)
from app.state import AppState

router = APIRouter(prefix="/contentsafety")

MAX_TEXT_LENGTH = 10_000

# Data-plane blocklist limits from the 2024-09-01 reference for
# "Text Blocklists - Add Or Update Blocklist Items" / "Create Or Update Text
# Blocklist". The error code for a violation was not verified against Azure.
MAX_BLOCKLIST_ITEMS_PER_REQUEST = 100
MAX_BLOCKLIST_NAME_LENGTH = 64
MAX_BLOCKLIST_ITEM_TEXT_LENGTH = 128
MAX_BLOCKLIST_DESCRIPTION_LENGTH = 1024
MAX_BLOCKLIST_ITEM_ID_LENGTH = 64
_BLOCKLIST_NAME_RE = re.compile(r"[0-9A-Za-z._~-]+")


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
    if not request.query_params.get("api-version"):
        return errors.content_safety_error(
            400,
            "MissingApiVersionParameter",
            "The api-version query parameter (?api-version=) is required for all requests.",
        )
    return None


async def _json_body(request: Request) -> dict[str, Any] | JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return errors.content_safety_error(400, "InvalidRequestBody", "Request body must be valid JSON.")
    if not isinstance(body, dict):
        return errors.content_safety_error(400, "InvalidRequestBody", "Request body must be a JSON object.")
    return body


@router.post("/text:analyze", response_model=None)
async def analyze(request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    state = _state(request)
    text = body.get("text")
    if not isinstance(text, str) or text == "":
        return errors.content_safety_error(400, "InvalidRequestBody", "'text' is required and must be a string.")
    if len(text) > MAX_TEXT_LENGTH:
        return errors.content_safety_error(
            400, "InvalidRequestBody", f"'text' must be at most {MAX_TEXT_LENGTH} characters."
        )
    categories = body.get("categories")
    if categories is not None:
        if not isinstance(categories, list) or not all(isinstance(item, str) for item in categories):
            return errors.content_safety_error(400, "InvalidRequestBody", "'categories' must be a list of strings.")
        known = {name.lower() for name in AZURE_CATEGORY_NAMES.values()}
        for item in categories:
            if item.lower() not in known:
                return errors.content_safety_error(
                    400,
                    "InvalidRequestBody",
                    f"Unknown category '{item}'. Expected one of Hate, SelfHarm, Sexual, Violence.",
                )
    output_type = body.get("outputType", "FourSeverityLevels")
    if output_type not in ("FourSeverityLevels", "EightSeverityLevels"):
        return errors.content_safety_error(
            400, "InvalidRequestBody", "'outputType' must be 'FourSeverityLevels' or 'EightSeverityLevels'."
        )
    blocklist_names = body.get("blocklistNames", [])
    if not isinstance(blocklist_names, list) or not all(isinstance(item, str) for item in blocklist_names):
        return errors.content_safety_error(400, "InvalidRequestBody", "'blocklistNames' must be a list of strings.")
    blocklists: list[Blocklist] = []
    for name in blocklist_names:
        blocklist = state.blocklists.get(name)
        if blocklist is None:
            return errors.content_safety_error(404, "NotFound", f"Blocklist '{name}' was not found.")
        blocklists.append(blocklist)
    halt_on_blocklist_hit = body.get("haltOnBlocklistHit", False)
    if not isinstance(halt_on_blocklist_hit, bool):
        return errors.content_safety_error(400, "InvalidRequestBody", "'haltOnBlocklistHit' must be a boolean.")

    state.safety_stats.record_analyze()
    matches = match_blocklists(text, blocklists)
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


@router.post("/text:shieldPrompt", response_model=None)
async def shield_prompt(request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    state = _state(request)
    user_prompt = body.get("userPrompt")
    documents = body.get("documents", [])
    if user_prompt is not None and not isinstance(user_prompt, str):
        return errors.content_safety_error(400, "InvalidRequestBody", "'userPrompt' must be a string.")
    if not isinstance(documents, list) or not all(isinstance(item, str) for item in documents):
        return errors.content_safety_error(400, "InvalidRequestBody", "'documents' must be a list of strings.")
    if user_prompt is None and not documents:
        return errors.content_safety_error(
            400, "InvalidRequestBody", "Provide 'userPrompt' and/or 'documents' to analyze."
        )
    prompt_attack = detect_jailbreak(user_prompt, state.config) if user_prompt is not None else False
    documents_analysis = [{"attackDetected": detect_jailbreak(document, state.config)} for document in documents]
    state.safety_stats.record_shield(prompt_attack or any(item["attackDetected"] for item in documents_analysis))
    payload: dict[str, Any] = {"documentsAnalysis": documents_analysis}
    if user_prompt is not None:
        payload["userPromptAnalysis"] = {"attackDetected": prompt_attack}
    return JSONResponse(content=payload)


# --- Blocklist management -------------------------------------------------


def _blocklist_summary(blocklist: Blocklist) -> dict[str, str]:
    return {"blocklistName": blocklist.name, "description": blocklist.description}


def _item_payload(item: BlocklistItem) -> dict[str, Any]:
    return {
        "blocklistItemId": item.item_id,
        "description": item.description,
        "text": item.text,
        "isRegex": item.is_regex,
    }


@router.post("/text/blocklists/{name}:addOrUpdateBlocklistItems", response_model=None)
async def add_or_update_blocklist_items(name: str, request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    state = _state(request)
    blocklist = state.blocklists.get(name)
    if blocklist is None:
        return errors.content_safety_error(404, "NotFound", f"Blocklist '{name}' was not found.")
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    items_raw = body.get("blocklistItems")
    if not isinstance(items_raw, list) or not items_raw:
        return errors.content_safety_error(
            400, "InvalidRequestBody", "'blocklistItems' is required and must be a non-empty list."
        )
    if len(items_raw) > MAX_BLOCKLIST_ITEMS_PER_REQUEST:
        return errors.content_safety_error(
            400,
            "InvalidRequestBody",
            f"You can add or update at most {MAX_BLOCKLIST_ITEMS_PER_REQUEST} blocklistItems in one request.",
        )
    parsed: list[BlocklistItem] = []
    seen_ids: set[str] = set()
    for item_raw in items_raw:
        if not isinstance(item_raw, dict):
            return errors.content_safety_error(400, "InvalidRequestBody", "Each blocklist item must be an object.")
        unknown_fields = set(item_raw) - {"blocklistItemId", "description", "isRegex", "text"}
        if unknown_fields:
            return errors.content_safety_error(
                400,
                "InvalidRequestBody",
                f"Unsupported blocklist item field(s): {', '.join(sorted(unknown_fields))}.",
            )
        text = item_raw.get("text")
        if not isinstance(text, str) or text == "":
            return errors.content_safety_error(
                400, "InvalidRequestBody", "Each blocklist item must have a non-empty string 'text'."
            )
        if len(text) > MAX_BLOCKLIST_ITEM_TEXT_LENGTH:
            return errors.content_safety_error(
                400,
                "InvalidRequestBody",
                f"Blocklist item 'text' must be at most {MAX_BLOCKLIST_ITEM_TEXT_LENGTH} characters.",
            )
        item_id = item_raw.get("blocklistItemId")
        if item_id is not None and (not isinstance(item_id, str) or item_id == ""):
            return errors.content_safety_error(
                400, "InvalidRequestBody", "'blocklistItemId' must be a non-empty string."
            )
        if item_id is not None and len(item_id) > MAX_BLOCKLIST_ITEM_ID_LENGTH:
            return errors.content_safety_error(
                400,
                "InvalidRequestBody",
                f"'blocklistItemId' must be at most {MAX_BLOCKLIST_ITEM_ID_LENGTH} characters.",
            )
        if item_id is not None and item_id in seen_ids:
            return errors.content_safety_error(400, "InvalidRequestBody", "'blocklistItemId' values must be unique.")
        if item_id is not None:
            seen_ids.add(item_id)
        is_regex = item_raw.get("isRegex", False)
        if not isinstance(is_regex, bool):
            return errors.content_safety_error(400, "InvalidRequestBody", "'isRegex' must be a boolean.")
        description = item_raw.get("description", "")
        if not isinstance(description, str):
            return errors.content_safety_error(400, "InvalidRequestBody", "'description' must be a string.")
        if len(description) > MAX_BLOCKLIST_DESCRIPTION_LENGTH:
            return errors.content_safety_error(
                400,
                "InvalidRequestBody",
                f"'description' must be at most {MAX_BLOCKLIST_DESCRIPTION_LENGTH} characters.",
            )
        if is_regex:
            try:
                re.compile(text)
            except re.error as exc:
                return errors.content_safety_error(400, "InvalidRequestBody", f"Invalid regular expression: {exc}")
        item = BlocklistItem(
            item_id=item_id or uuid.uuid4().hex,
            text=text,
            is_regex=is_regex,
            description=description,
        )
        parsed.append(item)
    for item in parsed:
        existing_index = next(
            (index for index, current in enumerate(blocklist.items) if current.item_id == item.item_id), None
        )
        if existing_index is None:
            blocklist.items.append(item)
        else:
            blocklist.items[existing_index] = item
    return JSONResponse(content={"blocklistItems": [_item_payload(item) for item in parsed]})


@router.post("/text/blocklists/{name}:removeBlocklistItems", response_model=None)
async def remove_blocklist_items(name: str, request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    state = _state(request)
    blocklist = state.blocklists.get(name)
    if blocklist is None:
        return errors.content_safety_error(404, "NotFound", f"Blocklist '{name}' was not found.")
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    item_ids = body.get("blocklistItemIds")
    if not isinstance(item_ids, list) or not all(isinstance(item, str) for item in item_ids):
        return errors.content_safety_error(400, "InvalidRequestBody", "'blocklistItemIds' must be a list of strings.")
    blocklist.items = [item for item in blocklist.items if item.item_id not in set(item_ids)]
    return Response(status_code=204)


@router.get("/text/blocklists/{name}/blocklistItems", response_model=None)
async def list_blocklist_items(name: str, request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    blocklist = _state(request).blocklists.get(name)
    if blocklist is None:
        return errors.content_safety_error(404, "NotFound", f"Blocklist '{name}' was not found.")
    return JSONResponse(content={"value": [_item_payload(item) for item in blocklist.items]})


@router.get("/text/blocklists", response_model=None)
async def list_blocklists(request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    blocklists = _state(request).blocklists
    return JSONResponse(content={"value": [_blocklist_summary(blocklist) for blocklist in blocklists.values()]})


@router.get("/text/blocklists/{name}", response_model=None)
async def get_blocklist(name: str, request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    blocklist = _state(request).blocklists.get(name)
    if blocklist is None:
        return errors.content_safety_error(404, "NotFound", f"Blocklist '{name}' was not found.")
    return JSONResponse(content=_blocklist_summary(blocklist))


@router.patch("/text/blocklists/{name}", response_model=None)
async def create_or_update_blocklist(name: str, request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    state = _state(request)
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    if len(name) > MAX_BLOCKLIST_NAME_LENGTH or not _BLOCKLIST_NAME_RE.fullmatch(name):
        return errors.content_safety_error(
            400,
            "InvalidRequestBody",
            f"'blocklistName' must be 1-{MAX_BLOCKLIST_NAME_LENGTH} characters of [0-9A-Za-z._~-].",
        )
    description = body.get("description", "")
    if not isinstance(description, str):
        return errors.content_safety_error(400, "InvalidRequestBody", "'description' must be a string.")
    if len(description) > MAX_BLOCKLIST_DESCRIPTION_LENGTH:
        return errors.content_safety_error(
            400,
            "InvalidRequestBody",
            f"'description' must be at most {MAX_BLOCKLIST_DESCRIPTION_LENGTH} characters.",
        )
    existing = state.blocklists.get(name)
    if existing is None:
        state.blocklists[name] = Blocklist(name=name, description=description)
        return JSONResponse(status_code=201, content=_blocklist_summary(state.blocklists[name]))
    existing.description = description
    return JSONResponse(content=_blocklist_summary(existing))


@router.delete("/text/blocklists/{name}", response_model=None)
async def delete_blocklist(name: str, request: Request) -> Response:
    gate = await _gates(request)
    if gate is not None:
        return gate
    state = _state(request)
    if name not in state.blocklists:
        return errors.content_safety_error(404, "NotFound", f"Blocklist '{name}' was not found.")
    referencing = referrers(state.config, "blocklist", name)
    if referencing:
        return errors.content_safety_error(
            409,
            "Conflict",
            f"Blocklist '{name}' is referenced by content filter(s) {referencing}; "
            "remove the reference first (PUT /foundry/management/content-filters/{name}, or the config file).",
        )
    del state.blocklists[name]
    return Response(status_code=204)
