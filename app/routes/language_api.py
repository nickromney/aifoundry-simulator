"""Azure AI Language ``analyze-text`` surface for PII entity recognition.

Serves ``POST /language/:analyze-text`` with ``kind: PiiEntityRecognition``,
the call APIM makes from a ``send-request`` policy to find and redact
personal data before a request reaches a model. Request and response shapes
follow the documented REST surface; detection itself is deterministic (see
``app/pii.py`` and docs/PII.md). Other ``analyze-text`` kinds are rejected
rather than silently accepted.
"""

from __future__ import annotations

import functools
from typing import Any, NamedTuple

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app import errors, json_body, wire
from app.auth import authorize
from app.pii import (
    CATEGORIES,
    DEFAULT_STRING_INDEX_TYPE,
    MODEL_VERSION,
    POLICY_KINDS,
    REDACTION_CHARACTERS,
    STRING_INDEX_TYPES,
    RedactionPolicy,
    canonical_category,
    detect,
    entity_payloads,
    redact,
    text_elements,
)
from app.routing import RouteTable
from app.state import AppState

router = RouteTable(prefix="/language", finish=functools.partial(wire.name_service, numbered=False))

# The versions a live resource took on 15 December 2026. Azure has others, which were not tried.
EARLY_API_VERSIONS = frozenset({"2022-05-01", "2023-04-01"})
LANGUAGE_API_VERSIONS = EARLY_API_VERSIONS | {"2025-11-01", "2025-11-15-preview", "2026-05-01"}
# Live checked ``redactionPolicies`` at these versions and then masked every entity with ``*`` whatever they said.
POLICIES_IGNORED = EARLY_API_VERSIONS | {"2025-11-01"}
# Microsoft's Language data limits for synchronous preconfigured features.
MAX_DOCUMENT_TEXT_ELEMENTS = 5_120
MAX_DOCUMENTS = 5


def _state(request: Request) -> AppState:
    return request.app.state.foundry


def _invalid(message: str, inner_code: str = "InvalidParameterValue") -> JSONResponse:
    return errors.language_error(400, "InvalidRequest", message, inner_code=inner_code)


async def _gates(request: Request) -> JSONResponse | None:
    state = _state(request)
    failure = await authorize(request, state.config, state.jwks, "language", subscription_key_header=True)
    if failure is not None and failure.kind != "key":
        return errors.language_error(401, failure.code, failure.message)
    if failure is not None:
        return errors.language_error(
            401,
            "401",
            "Access denied due to invalid subscription key or wrong API endpoint. Make sure to provide a valid "
            "key in the 'Ocp-Apim-Subscription-Key' header (or 'api-key' / 'Authorization: Bearer').",
        )
    if request.query_params.get("api-version") not in LANGUAGE_API_VERSIONS:
        return errors.resource_not_found()
    return None


def _refused(inner: str, message: str = "Invalid Request.") -> JSONResponse:
    """A parameter refusal as live sent it: no x-ms-error-code, and an outer message of its own."""
    innererror = {"code": "InvalidParameterValue", "message": inner}
    error = {"code": "InvalidRequest", "message": message, "innererror": innererror}
    return JSONResponse(status_code=400, content={"error": error})


def _refused_value(parameter: str) -> JSONResponse:
    return _refused(
        f"Invalid value for parameter '{parameter}'. Check the API documentation for valid task parameters "
        "aka.ms/language-service",
        "Invalid parameter in request",
    )


def _known(names: list[str]) -> set[str]:
    return {found for name in names if (found := canonical_category(name.strip())) is not None}


def _parse_policies(raw: Any) -> list[RedactionPolicy] | JSONResponse:
    if raw is None:
        return [RedactionPolicy(is_default=True)]
    if isinstance(raw, dict):
        return _refused_value("redactionPolicies.policyKind")
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        return _invalid("'redactionPolicies' must be a list of objects.")
    policies: list[RedactionPolicy] = []
    for item in raw:
        kind = item.get("policyKind", "characterMask")
        if kind not in POLICY_KINDS:
            return _invalid(f"Unsupported policyKind '{kind}'. The simulator supports {', '.join(POLICY_KINDS)}.")
        character = item.get("redactionCharacter", "*")
        if not isinstance(character, str) or character not in REDACTION_CHARACTERS:
            return _invalid(f"'redactionCharacter' must be one of {' '.join(sorted(REDACTION_CHARACTERS))}.")
        entity_types_raw = item.get("entityTypes")
        entity_types: frozenset[str] | None = None
        if entity_types_raw is not None:
            if not isinstance(entity_types_raw, list) or not all(isinstance(e, str) for e in entity_types_raw):
                return _invalid("'entityTypes' must be a list of strings.")
            resolved = {canonical_category(name) for name in entity_types_raw}
            entity_types = frozenset(name for name in resolved if name is not None)
        policies.append(
            RedactionPolicy(kind, character, entity_types=entity_types, is_default=item.get("isDefault") is True)
        )
    if sum(policy.is_default for policy in policies) != 1:
        return _refused("Must specify one default redaction policy.")
    return policies


def _document_error(document_id: str, message: str) -> dict[str, Any]:
    return {
        "id": document_id,
        "error": {
            "code": "InvalidArgument",
            "message": "Invalid document in request.",
            "innererror": {"code": "InvalidDocument", "message": message},
        },
    }


class _Parameters(NamedTuple):
    categories: set[str] | None
    string_index_type: str
    policies: list[RedactionPolicy]


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _included(parameters: dict[str, Any]) -> set[str] | None | JSONResponse:
    """The categories asked for, or None for all of them."""
    pii_categories = parameters.get("piiCategories")
    if pii_categories is None:
        return None
    if not _string_list(pii_categories):
        return _invalid("'piiCategories' must be a list of strings.")
    # A name the service does not know was ignored live, here and in the exclusions: no error, no entity.
    return _known(pii_categories)


def _excluded(parameters: dict[str, Any], version: str, categories: set[str] | None) -> set[str] | None | JSONResponse:
    excluded = parameters.get("excludePiiCategories")
    # The early versions have no exclusions: live ignored one and masked the entity.
    if excluded is None or version in EARLY_API_VERSIONS:
        return categories
    if not _string_list(excluded):
        return _invalid("'excludePiiCategories' must be a list of strings.")
    # An exclusion wins over an inclusion, and is applied before overlaps are resolved and before redaction.
    return (set(CATEGORIES) if categories is None else categories) - _known(excluded)


def _parse_parameters(body: dict[str, Any], version: str) -> _Parameters | JSONResponse:
    parameters = body.get("parameters", {})
    if not isinstance(parameters, dict):
        return _invalid("'parameters' must be an object.")
    model_version = parameters.get("modelVersion", "latest")
    if model_version not in ("latest", MODEL_VERSION):
        return _invalid(f"Unsupported modelVersion '{model_version}'. Use 'latest' or '{MODEL_VERSION}'.")
    categories = _included(parameters)
    if isinstance(categories, JSONResponse):
        return categories
    string_index_type = parameters.get("stringIndexType", DEFAULT_STRING_INDEX_TYPE)
    if not isinstance(string_index_type, str) or string_index_type not in STRING_INDEX_TYPES:
        return _refused_value("stringIndexType")
    categories = _excluded(parameters, version, categories)
    if isinstance(categories, JSONResponse):
        return categories
    policies = _parse_policies(parameters.get("redactionPolicies"))
    if isinstance(policies, JSONResponse):
        return policies
    if version in POLICIES_IGNORED:
        policies = [RedactionPolicy(is_default=True)]
    return _Parameters(categories, string_index_type, policies)


def _check_document(document: Any, seen_ids: set[str]) -> JSONResponse | None:
    if not isinstance(document, dict):
        return _invalid("Each document must be an object.", "InvalidDocument")
    document_id = document.get("id")
    if not isinstance(document_id, str) or document_id == "":
        return _invalid("Each document must have a non-empty string 'id'.", "InvalidDocument")
    if document_id in seen_ids:
        return _invalid("Request contains duplicated document ids. Make sure each document has a unique id.")
    seen_ids.add(document_id)
    if not isinstance(document.get("text"), str):
        return _invalid(f"Document '{document_id}' must have a string 'text'.", "InvalidDocument")
    language = document.get("language")
    if language is not None and not isinstance(language, str):
        return _invalid(f"Document '{document_id}' 'language' must be a string.", "InvalidDocument")
    return None


def _parse_documents(body: dict[str, Any]) -> list[dict[str, Any]] | JSONResponse:
    analysis_input = body.get("analysisInput")
    documents = analysis_input.get("documents") if isinstance(analysis_input, dict) else None
    if not isinstance(documents, list) or not documents:
        return _invalid("'analysisInput.documents' must be a non-empty list.", "MissingInputDocuments")
    if len(documents) > MAX_DOCUMENTS:
        return _invalid(
            f"Batch request contains too many records. Max {MAX_DOCUMENTS} records are permitted.",
            "InvalidDocumentBatch",
        )
    seen_ids: set[str] = set()
    for document in documents:
        if (refused := _check_document(document, seen_ids)) is not None:
            return refused
    return documents


def _document_problem(text: str) -> str | None:
    if text.strip() == "":
        return "Document text is empty."
    if len(text) > MAX_DOCUMENT_TEXT_ELEMENTS and text_elements(text)[-1] > MAX_DOCUMENT_TEXT_ELEMENTS:
        return (
            "A document within the request was too large to be processed. Limit document size to: "
            f"{MAX_DOCUMENT_TEXT_ELEMENTS} text elements."
        )
    return None


async def _read_body(request: Request) -> dict[str, Any] | JSONResponse:
    try:
        body = await json_body.read(request)
    except Exception:
        return _invalid("Request body must be valid JSON.", "InvalidRequestBodyFormat")
    if not isinstance(body, dict):
        return _invalid("Request body must be a JSON object.", "InvalidRequestBodyFormat")
    if body.get("kind") != "PiiEntityRecognition":
        return _invalid(f"Unsupported kind '{body.get('kind')}'. The simulator implements only 'PiiEntityRecognition'.")
    return body


@router.post("/:analyze-text")
async def analyze_text(request: Request) -> Response:
    if (gate := await _gates(request)) is not None:
        return gate
    body = await _read_body(request)
    if isinstance(body, JSONResponse):
        return body
    version = request.query_params["api-version"]
    parameters = _parse_parameters(body, version)
    if isinstance(parameters, JSONResponse):
        return parameters
    documents = _parse_documents(body)
    if isinstance(documents, JSONResponse):
        return documents

    typed = version not in EARLY_API_VERSIONS
    masked = version not in POLICIES_IGNORED
    simulation_triggers = _state(request).config.simulation_triggers
    results: list[dict[str, Any]] = []
    document_errors: list[dict[str, Any]] = []
    for document in documents:
        document_id = document["id"]
        text = document["text"]
        if (problem := _document_problem(text)) is not None:
            document_errors.append(_document_error(document_id, problem))
            continue
        entities = detect(text, parameters.categories, simulation_triggers=simulation_triggers)
        redaction = redact(text, entities, parameters.policies)
        payloads = entity_payloads(
            text,
            entities,
            parameters.string_index_type,
            typed=typed,
            redaction=redaction if masked else None,
        )
        results.append({"redactedText": redaction.text, "id": document_id, "entities": payloads, "warnings": []})

    return JSONResponse(
        content={
            "kind": "PiiEntityRecognitionResults",
            "results": {"documents": results, "errors": document_errors, "modelVersion": MODEL_VERSION},
        }
    )
