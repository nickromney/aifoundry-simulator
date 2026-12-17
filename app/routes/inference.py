"""Inference surfaces.

Three route families front the same pipeline, mirroring how Azure AI
Foundry exposes model deployments:

- Azure OpenAI deployment-scoped:
  ``/openai/deployments/{deployment}/...?api-version=...``
- Foundry next-generation v1 (model selected by request body, no
  api-version): ``/openai/v1/...``
- Azure AI Model Inference (used for non-OpenAI models in Foundry):
  ``/models/...?api-version=...``
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Mapping
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app import errors, model_rules, pipeline, responses, wire
from app.auth import authorize
from app.config import Deployment
from app.request_log import outcome_for
from app.response_store import Page, StoredResponse
from app.routing import RouteTable
from app.state import AppState

azure_router = RouteTable(finish=wire.name_service)
v1_router = RouteTable(prefix="/openai/v1", finish=wire.name_service)
models_router = RouteTable(prefix="/models", finish=wire.name_service)
MODEL_INFERENCE_API_VERSION = "2024-05-01-preview"
MODEL_ROUTER_AUTO = "auto"

# What the request log calls each runner's work.
_OPERATIONS = {
    pipeline.run_chat_completion: "chat.completions",
    pipeline.run_embeddings: "embeddings",
    responses.run_responses: "responses",
}


def _state(request: Request) -> AppState:
    return request.app.state.foundry


# request.state attribute set once the caller's credential has been read, whether or not it was then refused.
_CALLER_READ = "foundry_caller_read"


async def _auth_or_error(request: Request) -> JSONResponse | None:
    state = _state(request)
    failure = await authorize(request, state.config, state.jwks, "inference")
    setattr(request.state, _CALLER_READ, failure is None or failure.kind != "key")
    return None if failure is None else errors.auth_failure(failure)


def _name_client_request(request: Request, response: Response) -> Response:
    """``response`` with the ``x-ms-client-request-id`` a model route's reply carried on 11 and 15 December 2026.

    A caller with no credential, or one that is neither a key nor a token,
    got none. A token that was refused got it.
    """
    if getattr(request.state, _CALLER_READ):
        response.headers[wire.CLIENT_REQUEST_ID] = request.headers.get(wire.CLIENT_REQUEST_ID) or wire.NOT_SET
    return response


# Live refused 2022-12-01 for chat and took 2023-05-15; Microsoft's first version with chat is between them.
# Only chat was tried, and embeddings were in the first version.
EARLIEST_CHAT, EARLIEST_EMBEDDINGS = "2023-03-15", "2022-12-01"


def _api_version_or_error(request: Request, earliest: str) -> JSONResponse | None:
    if errors.api_version_unserved(request.query_params.get("api-version"), earliest):
        return errors.resource_not_found()
    return None


def _model_inference_api_version_or_error(request: Request) -> JSONResponse | None:
    """Live took this one version, or none at all."""
    if request.query_params.get("api-version", MODEL_INFERENCE_API_VERSION) != MODEL_INFERENCE_API_VERSION:
        return errors.resource_not_found()
    return None


def _v1_api_version_or_error(request: Request) -> JSONResponse | None:
    version = request.query_params.get("api-version")
    if version is not None and version not in {"v1", "preview"}:
        return errors.openai_error(
            400,
            "The api-version query parameter for the v1 surface must be 'v1' or 'preview'.",
            code="invalid_api_version",
            param="api-version",
        )
    return None


def _wrong_kind(deployment: Deployment, kind: str) -> JSONResponse | None:
    """The error for a chat request to an embeddings deployment, or the reverse."""
    if deployment.kind == kind:
        return None
    operation = "chatCompletion" if kind == "chat" else "embeddings"
    return errors.openai_error(
        400,
        f"The {operation} operation does not work with the specified model, "
        f"'{deployment.model}' (deployment '{deployment.name}').",
        code="OperationNotSupported",
    )


def _resolve(request: Request, deployment_name: str, kind: str) -> Deployment | JSONResponse:
    deployment = _state(request).config.deployment(deployment_name)
    if deployment is None:
        return errors.deployment_not_found(deployment_name)
    return _wrong_kind(deployment, kind) or deployment


async def _v1_gates(request: Request) -> JSONResponse | None:
    """Authentication, then the optional v1 api-version: the gates of every /openai/v1 route."""
    return await _auth_or_error(request) or _v1_api_version_or_error(request)


async def _model_from_body(
    request: Request, *, required: bool = True, model_inference: bool = False, kind: str = "chat"
) -> str | None | JSONResponse:
    body = await wire.read_json_body(request, model_inference=model_inference)
    if isinstance(body, JSONResponse):
        return body
    if not isinstance(body.get("model"), str) or not body["model"]:
        if not required:
            if body.get("model") in (None, ""):
                return None
            # Only Model Inference makes the model optional; one that is sent still has to be a name.
            # Live embeddings looked a number up as a name and found no deployment.
            return (
                errors.missed_model_deployment() if kind == "chat" else errors.v1_deployment_not_found(embeddings=True)
            )
        if model_inference:
            return errors.model_inference_error(
                422,
                "missing_required_parameter",
                "The model parameter is required.",
                location=["model"],
            )
        return errors.openai_error(400, "'model' is required and must name a deployment.", param="model")
    return body["model"]


async def _run(request: Request, deployment: Deployment, runner: Any, **options: Any) -> Response:
    """Run ``runner`` for ``deployment`` unless an operator fault rule fires first.

    Every inference route reaches its pipeline runner through here, after
    authentication and deployment resolution, so fault rules, the
    deployment's rate limits and the request log cover all three route families and never mask an
    auth or routing error. A fault is decided first: an injected failure is
    not counted against the deployment's limits.
    """
    state = _state(request)
    started = time.perf_counter()
    response, injected = await _answer(state, request, deployment, runner, options)
    served = model_rules.served_model(deployment)
    # Every inference route names the model and version on an answer, and on no refusal.
    if served and response.status_code == 200 and not injected:
        response.headers["x-ms-served-model"] = served
    state.requests.record(
        deployment=deployment.name,
        operation=_OPERATIONS[runner],
        status=response.status_code,
        outcome=outcome_for(
            response.status_code, blocked=getattr(request.state, wire.PROMPT_BLOCKED, False), injected=injected
        ),
        duration_ms=(time.perf_counter() - started) * 1000,
        total_tokens=getattr(request.state, wire.TOKENS_USED, 0),
        cache=response.headers.get("x-semantic-cache"),
        stream=response.media_type == "text/event-stream",
    )
    return response


async def _answer(
    state: AppState, request: Request, deployment: Deployment, runner: Any, options: dict[str, Any]
) -> tuple[Response, bool]:
    """The response for one request, and whether a fault rule produced it."""
    decision = state.faults.decide(deployment.name)
    if decision.latency_ms > 0:
        await asyncio.sleep(decision.latency_ms / 1000)
    if decision.fault is not None:
        return errors.injected_fault(decision.fault), True
    # Only a token limit needs the estimate, so only then is the body read here as well.
    estimate = await wire.arrival_tokens(request, state) if deployment.tokens_per_minute is not None else 0
    admission = state.rate_limits.admit(deployment, estimate)
    if admission is None:
        return await runner(state, deployment, request, **options), False
    if not admission.allowed:
        surface = "responses" if runner is responses.run_responses else None
        if surface is None and runner is pipeline.run_chat_completion and request.url.path.startswith("/openai/v1/"):
            surface = "v1_chat"
        if runner is pipeline.run_embeddings and request.url.path.startswith("/openai/v1/"):
            surface = "embeddings"
        return errors.rate_limit_exceeded(admission, surface=surface, model=deployment.name), False
    response = await runner(state, deployment, request, **options)
    # The request was charged its estimate when it arrived. A semantic-cache hit used no model, so it gets that back.
    cached = response.headers.get("x-semantic-cache") == "hit"
    charged = state.rate_limits.settle(deployment, admission, estimate if cached else 0)
    if response.status_code == 200 or isinstance(response, errors.Metered):
        # A live embeddings answer carried the token limit and what was left of it, and nothing else.
        response.headers.update(charged.headers(totals_only=deployment.kind == "embeddings"))
    return response, False


def _model_not_found(model: str) -> JSONResponse:
    return errors.openai_error(
        404,
        f"The model '{model}' does not exist or you do not have access to it. The simulator routes "
        "'model' to deployment names; check /foundry/management/deployments for the loaded set.",
        code="model_not_found",
    )


# --- Azure OpenAI deployment-scoped surface -------------------------------


async def _azure_dispatch(request: Request, kind: str, earliest: str, runner: Any) -> Response:
    if (refused := await _auth_or_error(request)) is not None:
        return _name_client_request(request, refused)
    if (unserved := _api_version_or_error(request, earliest)) is not None:
        # A version it does not serve is a path the account does not have, so no model route names the request.
        return unserved
    deployment = _resolve(request, request.path_params["deployment_name"], kind)
    if isinstance(deployment, JSONResponse):
        return _name_client_request(request, deployment)
    return _name_client_request(request, await _run(request, deployment, runner))


@azure_router.post("/openai/deployments/{deployment_name}/chat/completions")
async def azure_chat_completions(request: Request) -> Response:
    return await _azure_dispatch(request, "chat", EARLIEST_CHAT, pipeline.run_chat_completion)


@azure_router.post("/openai/deployments/{deployment_name}/embeddings")
async def azure_embeddings(request: Request) -> Response:
    return await _azure_dispatch(request, "embeddings", EARLIEST_EMBEDDINGS, pipeline.run_embeddings)


# --- Foundry v1 surface ---------------------------------------------------


async def _v1_dispatch(request: Request, kind: str, runner: Any, *, model_inference: bool = False) -> Response:
    response = await _v1_answer(request, kind, runner, model_inference=model_inference)
    if runner is responses.run_responses and errors.from_project(request):
        # A project's Responses replies never had it, though its chat replies did.
        return response
    if model_inference and kind == "embeddings" and response.status_code != 404:
        # Nor did /models embeddings, but for a model with no deployment.
        return response
    return _name_client_request(request, response)


async def _v1_answer(request: Request, kind: str, runner: Any, *, model_inference: bool) -> Response:
    if (gate := await (_auth_or_error(request) if model_inference else _v1_gates(request))) is not None:
        return gate
    model = await _model_from_body(
        request,
        required=not model_inference,
        model_inference=model_inference,
        kind=kind,
    )
    if isinstance(model, JSONResponse):
        return model
    if model is None:
        candidates = [
            deployment for deployment in _state(request).config.deployments.values() if deployment.kind == kind
        ]
        if len(candidates) != 1:
            return errors.model_inference_error(
                422,
                "missing_required_parameter",
                "The model parameter is required when more than one compatible deployment is configured.",
                location=["model"],
            )
        model = candidates[0].name
    deployment = _state(request).config.deployment(model)
    if deployment is None and model == MODEL_ROUTER_AUTO and kind == "chat" and not model_inference:
        # Model router: Azure picks a model and names it in the response. Here
        # the first chat deployment answers, unless one is itself named "auto".
        deployment = next((d for d in _state(request).config.deployments.values() if d.kind == "chat"), None)
        model = deployment.name if deployment is not None else model
    if deployment is None:
        if runner is responses.run_responses and errors.from_project(request):
            return errors.surface_error(404, errors.V1_DEPLOYMENT_NOT_FOUND, project=True, code="DeploymentNotFound")
        return errors.v1_deployment_not_found(embeddings=kind == "embeddings")
    wrong_kind = _wrong_kind(deployment, kind)
    if wrong_kind is not None:
        return wrong_kind
    # An Azure OpenAI reasoning model answered /models as it answers /openai/v1, on 15 December 2026. Any other
    # chat model keeps the shapes Microsoft documents for Model Inference.
    if model_inference and (kind == "embeddings" or model_rules.reasoning_model(deployment) is None):
        return await _run(request, deployment, runner, model_inference=True)
    return await _run(request, deployment, runner)


@v1_router.post("/chat/completions")
async def v1_chat_completions(request: Request) -> Response:
    return await _v1_dispatch(request, "chat", pipeline.run_chat_completion)


@v1_router.post("/embeddings")
async def v1_embeddings(request: Request) -> Response:
    if errors.from_project(request):
        return await _auth_or_error(request) or errors.project_route_not_found()
    return await _v1_dispatch(request, "embeddings", pipeline.run_embeddings)


@v1_router.post("/responses")
async def v1_responses(request: Request) -> Response:
    return await _v1_dispatch(request, "chat", responses.run_responses)


def _stored_response(request: Request, response_id: str) -> StoredResponse | JSONResponse:
    record = _state(request).responses.get(response_id)
    return errors.response_not_found(response_id) if record is None else record


@v1_router.get("/responses/{response_id}/input_items")
async def v1_response_input_items(request: Request) -> Response:
    response_id = request.path_params["response_id"]
    if (gate := await _v1_gates(request)) is not None:
        return gate
    responses_store = _state(request).responses
    if not responses_store.has(response_id):
        return errors.response_not_found(response_id)
    query = request.query_params
    options = _list_options(query)
    if isinstance(options, JSONResponse):
        return options
    order, limit = options
    # ``before`` is taken and changes nothing, as it did live, alone or with ``after``.
    return _page_response(
        responses_store.input_items(response_id, limit=limit, order=order, after=query.get("after")), query
    )


@v1_router.post("/responses/{response_id}/cancel")
async def v1_cancel_response(request: Request) -> Response:
    response_id = request.path_params["response_id"]
    if (gate := await _v1_gates(request)) is not None:
        return gate
    record = _stored_response(request, response_id)
    if isinstance(record, JSONResponse):
        return record
    return errors.openai_error(
        400,
        f"Response '{response_id}' is not in progress and cannot be cancelled.",
        code="response_not_in_progress",
    )


@v1_router.delete("/responses/{response_id}")
async def v1_delete_response(request: Request) -> Response:
    response_id = request.path_params["response_id"]
    if (gate := await _v1_gates(request)) is not None:
        return gate
    state = _state(request)
    if not state.responses.delete(response_id):
        return errors.response_not_found(response_id)
    return JSONResponse(content={"id": response_id, "object": "response.deleted", "deleted": True})


@v1_router.get("/responses/{response_id}")
async def v1_get_response(request: Request) -> Response:
    response_id = request.path_params["response_id"]
    if (gate := await _v1_gates(request)) is not None:
        return gate
    record = _stored_response(request, response_id)
    return record if isinstance(record, JSONResponse) else JSONResponse(content=record.payload)


# Conversations: named lists of items that Responses requests read and append to.

MAX_CONVERSATION_ITEMS_PER_REQUEST = 20


async def _conversation_gates(request: Request) -> JSONResponse | None:
    """The v1 gates, then the account's refusal: only a project serves conversations.

    A live account answered both creating and reading one as a path it does not have.
    """
    if (gate := await _v1_gates(request)) is not None:
        return gate
    return None if errors.from_project(request) else errors.resource_not_found()


async def _conversation_body(request: Request) -> dict[str, Any] | JSONResponse:
    """Run the conversation gates, then return the JSON object body."""
    return await _conversation_gates(request) or await wire.read_json_body(request)


def _metadata(body: dict[str, Any]) -> dict[str, str] | JSONResponse:
    metadata = body.get("metadata")
    if metadata is None:
        return {}
    if not wire.is_metadata(metadata):
        return errors.openai_error(400, "'metadata' must be an object of string keys and values.", param="metadata")
    return metadata


def _conversation_entries(body: dict[str, Any], *, required: bool) -> list[responses.Entry] | JSONResponse:
    items = body.get("items")
    if items is None and not required:
        return []
    if isinstance(items, list) and len(items) > MAX_CONVERSATION_ITEMS_PER_REQUEST:
        return errors.openai_error(
            400, f"At most {MAX_CONVERSATION_ITEMS_PER_REQUEST} items may be added at a time.", param="items"
        )
    if not isinstance(items, list):
        return errors.openai_error(400, "'items' must be an array of input items.", param="items")
    return responses.response_input_entries(items, "items") if items else []


MAX_PAGE = 100


def _list_options(query: Mapping[str, str]) -> tuple[str, int] | JSONResponse:
    """A list route's ``order`` (default newest first) and ``limit`` (default 20, 0 to 100), checked in that order.

    The refusals are a live response's input_items replies of 15 December 2026,
    but for a negative limit, which follows the API's wording for other fields.
    """
    order = query.get("order", "desc")
    if order not in ("asc", "desc"):
        return errors.openai_error(
            400,
            f"Invalid value: '{order}'. Supported values are: 'asc' and 'desc'.",
            param="order",
            code="invalid_value",
        )
    raw = query.get("limit", "20")
    if re.fullmatch(r"-?[0-9]+", raw) is None:
        return errors.openai_error(
            400,
            "Invalid type for 'limit': expected an integer, but got a string value that could not be converted "
            "into an integer.",
            param="limit",
            code="invalid_type",
        )
    digits = raw.lstrip("-").lstrip("0") or "0"
    if raw.startswith("-") and digits != "0":
        return errors.openai_error(
            400,
            f"Invalid 'limit': integer below minimum value. Expected a value >= 0, but got -{digits} instead.",
            param="limit",
            code="integer_below_min_value",
        )
    # Compared by length first: int() refuses a very long run of digits.
    if len(digits) > len(str(MAX_PAGE)) or int(digits) > MAX_PAGE:
        return errors.openai_error(
            400,
            f"Invalid 'limit': integer above maximum value. Expected a value <= {MAX_PAGE}, but got {digits} instead.",
            param="limit",
            code="integer_above_max_value",
        )
    return order, int(digits)


def _page_response(page: Page | None, query: Mapping[str, str]) -> JSONResponse:
    """A page as a list; None is a page whose ``after`` named no item."""
    if page is None:
        return errors.openai_error(404, f"No item found with id '{query['after']}'", param="after")
    return _item_list(page.data, has_more=page.has_more)


def _item_list(items: list[dict[str, Any]], *, has_more: bool = False) -> JSONResponse:
    return JSONResponse(
        content={
            "object": "list",
            "data": items,
            "has_more": has_more,
            "first_id": items[0]["id"] if items else None,
            "last_id": items[-1]["id"] if items else None,
        }
    )


def _conversation_missing(request: Request, conversation_id: str, *, items: bool = False) -> JSONResponse:
    """A project's refusal for a conversation that is not there."""
    return errors.project_conversation_missing(request, _state(request).config.name, conversation_id, items=items)


@v1_router.post("/conversations")
async def v1_create_conversation(request: Request) -> Response:
    body = await _conversation_body(request)
    if isinstance(body, JSONResponse):
        return body
    metadata = _metadata(body)
    if isinstance(metadata, JSONResponse):
        return metadata
    entries = _conversation_entries(body, required=False)
    if isinstance(entries, JSONResponse):
        return entries
    return JSONResponse(content=_state(request).conversations.create(metadata, entries))


@v1_router.get("/conversations/{conversation_id}")
async def v1_get_conversation(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    if (gate := await _conversation_gates(request)) is not None:
        return gate
    resource = _state(request).conversations.get(conversation_id)
    return _conversation_missing(request, conversation_id) if resource is None else JSONResponse(content=resource)


@v1_router.post("/conversations/{conversation_id}")
async def v1_update_conversation(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    body = await _conversation_body(request)
    if isinstance(body, JSONResponse):
        return body
    metadata = _metadata(body)
    if isinstance(metadata, JSONResponse):
        return metadata
    resource = _state(request).conversations.set_metadata(conversation_id, metadata)
    return _conversation_missing(request, conversation_id) if resource is None else JSONResponse(content=resource)


@v1_router.delete("/conversations/{conversation_id}")
async def v1_delete_conversation(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    if (gate := await _conversation_gates(request)) is not None:
        return gate
    if not _state(request).conversations.delete(conversation_id):
        return _conversation_missing(request, conversation_id)
    return JSONResponse(content={"id": conversation_id, "object": "conversation.deleted", "deleted": True})


@v1_router.get("/conversations/{conversation_id}/items")
async def v1_list_conversation_items(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    if (gate := await _conversation_gates(request)) is not None:
        return gate
    conversations = _state(request).conversations
    # A missing conversation outranks a malformed query.
    if conversations.get(conversation_id) is None:
        return _conversation_missing(request, conversation_id, items=True)
    query = request.query_params
    options = _list_options(query)
    if isinstance(options, JSONResponse):
        return options
    order, limit = options
    return _page_response(
        conversations.page(conversation_id, limit=limit, order=order, after=query.get("after")), query
    )


@v1_router.post("/conversations/{conversation_id}/items")
async def v1_create_conversation_items(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    body = await _conversation_body(request)
    if isinstance(body, JSONResponse):
        return body
    entries = _conversation_entries(body, required=True)
    if isinstance(entries, JSONResponse):
        return entries
    if not _state(request).conversations.append(conversation_id, entries):
        return _conversation_missing(request, conversation_id)
    return _item_list([item for item, _ in entries])


@v1_router.get("/conversations/{conversation_id}/items/{item_id}")
async def v1_get_conversation_item(request: Request) -> Response:
    conversation_id, item_id = request.path_params["conversation_id"], request.path_params["item_id"]
    if (gate := await _conversation_gates(request)) is not None:
        return gate
    conversations = _state(request).conversations
    item = conversations.item(conversation_id, item_id)
    if item is not None:
        return JSONResponse(content=item)
    if conversations.get(conversation_id) is None:
        return _conversation_missing(request, conversation_id)
    return errors.openai_error(404, f"Item with id '{item_id}' not found.", code="item_not_found")


@v1_router.delete("/conversations/{conversation_id}/items/{item_id}")
async def v1_delete_conversation_item(request: Request) -> Response:
    conversation_id, item_id = request.path_params["conversation_id"], request.path_params["item_id"]
    if (gate := await _conversation_gates(request)) is not None:
        return gate
    conversations = _state(request).conversations
    if conversations.get(conversation_id) is None:
        return _conversation_missing(request, conversation_id)
    resource = conversations.delete_item(conversation_id, item_id)
    if resource is None:
        return errors.openai_error(404, f"Item with id '{item_id}' not found.", code="item_not_found")
    return JSONResponse(content=resource)


def _model_payload(state: AppState, deployment: Deployment) -> dict[str, Any]:
    return {
        "id": deployment.name,
        "object": "model",
        "created": int(state.started_at),
        "owned_by": "aifoundry-simulator",
    }


@v1_router.get("/models")
async def v1_list_models(request: Request) -> Response:
    if (gate := await _v1_gates(request)) is not None:
        return gate
    state = _state(request)
    data = [_model_payload(state, deployment) for deployment in state.config.deployments.values()]
    return JSONResponse(content={"object": "list", "data": data})


@v1_router.get("/models/{model_id}")
async def v1_get_model(request: Request) -> Response:
    model_id = request.path_params["model_id"]
    if (gate := await _v1_gates(request)) is not None:
        return gate
    state = _state(request)
    deployment = state.config.deployment(model_id)
    if deployment is None:
        return _model_not_found(model_id)
    return JSONResponse(content=_model_payload(state, deployment))


# --- Azure AI Model Inference surface -------------------------------------


@models_router.post("/chat/completions")
async def models_chat_completions(request: Request) -> Response:
    if (gate := _model_inference_api_version_or_error(request)) is not None:
        return gate
    return await _v1_dispatch(request, "chat", pipeline.run_chat_completion, model_inference=True)


@models_router.post("/embeddings")
async def models_embeddings(request: Request) -> Response:
    if (gate := _model_inference_api_version_or_error(request)) is not None:
        return gate
    return await _v1_dispatch(request, "embeddings", pipeline.run_embeddings, model_inference=True)
