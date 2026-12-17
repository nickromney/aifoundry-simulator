"""Inference routes.

Four endpoints (GLOSSARY.md) front the same pipeline, mirroring how Azure AI
Foundry exposes model deployments:

- Azure OpenAI deployment-scoped:
  ``/openai/deployments/{deployment}/...?api-version=...``
- Foundry next-generation v1 (model selected by request body, no
  api-version): ``/openai/v1/...``, on the account or under a project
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

from app import errors, model_rules, pipeline, refusals, responses, wire
from app.auth import authorize
from app.config import Deployment
from app.refusals import Endpoint, Operation, Refusal, v1_endpoint
from app.request_log import outcome_for
from app.response_store import Page, StoredResponse
from app.routing import RouteTable
from app.state import AppState

azure_router = RouteTable(finish=wire.name_service)
v1_router = RouteTable(prefix="/openai/v1", finish=wire.name_service)
models_router = RouteTable(prefix="/models", finish=wire.name_service)
MODEL_INFERENCE_API_VERSION = "2024-05-01-preview"
MODEL_ROUTER_AUTO = "auto"

_RUNNERS = {
    Operation.CHAT: pipeline.run_chat_completion,
    Operation.EMBEDDINGS: pipeline.run_embeddings,
    Operation.RESPONSES: responses.run_responses,
}


def _state(request: Request) -> AppState:
    return request.app.state.foundry


# request.state attribute set once the caller's credential has been read, whether or not it was then refused.
_CALLER_READ = "foundry_caller_read"


async def _authenticate(request: Request) -> None:
    state = _state(request)
    failure = await authorize(request, state.config, state.jwks, "inference")
    setattr(request.state, _CALLER_READ, failure is None or failure.kind != "key")
    if failure is not None:
        raise refusals.unauthorized(failure)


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


def _check_v1_version(request: Request) -> None:
    version = request.query_params.get("api-version")
    if version is not None and version not in {"v1", "preview"}:
        raise refusals.own_words(
            "The api-version query parameter for the v1 surface must be 'v1' or 'preview'.",
            code="invalid_api_version",
            param="api-version",
        )


async def _v1_gates(request: Request) -> None:
    """Authentication, then the optional v1 api-version: the gates of every /openai/v1 route."""
    await _authenticate(request)
    _check_v1_version(request)


def _kind(operation: Operation) -> str:
    """The kind of deployment that serves an operation."""
    return "embeddings" if operation is Operation.EMBEDDINGS else "chat"


async def _model_inference_model(request: Request, kind: str) -> str:
    """The deployment a Model Inference request names, or the only one of its kind when it names none."""
    model = (await wire.read_json_body(request)).get("model")
    if model not in (None, ""):
        if not isinstance(model, str):
            raise refusals.model_not_a_name()
        return model
    candidates = [deployment for deployment in _state(request).config.deployments.values() if deployment.kind == kind]
    if len(candidates) != 1:
        raise refusals.model_required(
            "The model parameter is required when more than one compatible deployment is configured."
        )
    return candidates[0].name


async def _v1_model(request: Request, kind: str) -> str:
    """The deployment a v1 request names, or the one the model router picks."""
    model = (await wire.read_json_body(request)).get("model")
    if not isinstance(model, str) or not model:
        raise refusals.own_words("'model' is required and must name a deployment.", param="model")
    deployments = _state(request).config.deployments
    if model == MODEL_ROUTER_AUTO and kind == "chat" and model not in deployments:
        # Azure picks a model and names it in the response. Here the first chat deployment answers, unless one is
        # itself named "auto".
        return next((name for name, deployment in deployments.items() if deployment.kind == "chat"), model)
    return model


async def _deployment(request: Request, endpoint: Endpoint, operation: Operation) -> Deployment:
    """The deployment a request is for, once its credential and api-version have been checked."""
    kind, version = _kind(operation), request.query_params.get("api-version")
    if endpoint is Endpoint.DEPLOYMENT:
        await _authenticate(request)
        if errors.api_version_unserved(version, EARLIEST_EMBEDDINGS if kind == "embeddings" else EARLIEST_CHAT):
            raise refusals.not_served()
        name = request.path_params["deployment_name"]
    elif endpoint is Endpoint.MODEL_INFERENCE:
        # Live took this one version, or none at all.
        if version not in (None, MODEL_INFERENCE_API_VERSION):
            raise refusals.not_served()
        await _authenticate(request)
        name = await _model_inference_model(request, kind)
    else:
        await _v1_gates(request)
        name = await _v1_model(request, kind)
    deployment = _state(request).config.deployment(name)
    if deployment is None:
        raise refusals.no_deployment(name)
    if deployment.kind != kind:
        asked = "chatCompletion" if kind == "chat" else "embeddings"
        raise refusals.own_words(
            f"The {asked} operation does not work with the specified model, "
            f"'{deployment.model}' (deployment '{deployment.name}').",
            code="OperationNotSupported",
        )
    return deployment


async def _dispatch(request: Request, endpoint: Endpoint, operation: Operation) -> Response:
    """Serve an operation, or send its refusal as ``endpoint`` words it."""
    try:
        deployment = await _deployment(request, endpoint, operation)
        response = await _run(request, deployment, endpoint, operation)
    except Refusal as refused:
        response = refused.reply(endpoint, operation)
    if isinstance(response, errors.Unserved):
        # A version it does not serve is a path the account does not have, so no model route names the request.
        return response
    if endpoint is Endpoint.PROJECT and operation is Operation.RESPONSES:
        # A project's Responses replies never had it, though its chat replies did.
        return response
    if endpoint is Endpoint.MODEL_INFERENCE and operation is Operation.EMBEDDINGS and response.status_code != 404:
        # Nor did /models embeddings, but for a model with no deployment.
        return response
    return _name_client_request(request, response)


def _answering_endpoint(endpoint: Endpoint, operation: Operation, deployment: Deployment) -> Endpoint:
    """The endpoint whose request rules and refusals ``deployment`` answers with.

    An Azure OpenAI reasoning model answered /models chat as it answers /openai/v1, on 15 December 2026. Any other
    chat model keeps the shapes Microsoft documents for Model Inference.
    """
    if endpoint is Endpoint.MODEL_INFERENCE and operation is Operation.CHAT and model_rules.reasoning_model(deployment):
        return Endpoint.ACCOUNT
    return endpoint


async def _run(request: Request, deployment: Deployment, endpoint: Endpoint, operation: Operation) -> Response:
    """Run ``operation`` on ``deployment`` unless an operator fault rule fires first.

    Every inference route reaches its pipeline runner through here, after
    authentication and deployment resolution, so fault rules, the
    deployment's rate limits and the request log cover every endpoint and never mask an
    auth or routing error. A fault is decided first: an injected failure is
    not counted against the deployment's limits.
    """
    state = _state(request)
    started = time.perf_counter()
    response, injected = await _answer(state, request, deployment, endpoint, operation)
    served = model_rules.served_model(deployment)
    # Every inference route names the model and version on an answer, and on no refusal.
    if served and response.status_code == 200 and not injected:
        response.headers["x-ms-served-model"] = served
    state.requests.record(
        deployment=deployment.name,
        operation=operation.value,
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
    state: AppState, request: Request, deployment: Deployment, endpoint: Endpoint, operation: Operation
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
    if admission is not None and not admission.allowed:
        return refusals.rate_limited(admission, deployment.name).reply(endpoint, operation), False
    answering = _answering_endpoint(endpoint, operation, deployment)
    try:
        response = await _RUNNERS[operation](state, deployment, request, answering)
    except Refusal as refused:
        # Answered here, not by the route: a refused request is logged and charged like any other.
        setattr(request.state, wire.PROMPT_BLOCKED, refused.blocked)
        response = refused.reply(answering, operation)
    if admission is None:
        return response, False
    # The request was charged its estimate when it arrived. A semantic-cache hit used no model, so it gets that back.
    cached = response.headers.get("x-semantic-cache") == "hit"
    charged = state.rate_limits.settle(deployment, admission, estimate if cached else 0)
    if response.status_code == 200 or isinstance(response, errors.Metered):
        # A live embeddings answer carried the token limit and what was left of it, and nothing else.
        response.headers.update(charged.headers(totals_only=deployment.kind == "embeddings"))
    return response, False


# --- Azure OpenAI deployment-scoped ---------------------------------------


@azure_router.post("/openai/deployments/{deployment_name}/chat/completions")
async def azure_chat_completions(request: Request) -> Response:
    return await _dispatch(request, Endpoint.DEPLOYMENT, Operation.CHAT)


@azure_router.post("/openai/deployments/{deployment_name}/embeddings")
async def azure_embeddings(request: Request) -> Response:
    return await _dispatch(request, Endpoint.DEPLOYMENT, Operation.EMBEDDINGS)


# --- Foundry v1, on the account and its projects ---------------------------


@v1_router.post("/chat/completions")
async def v1_chat_completions(request: Request) -> Response:
    return await _dispatch(request, v1_endpoint(request), Operation.CHAT)


@v1_router.post("/embeddings")
async def v1_embeddings(request: Request) -> Response:
    if errors.from_project(request):
        await _authenticate(request)
        raise refusals.no_project_embeddings()
    return await _dispatch(request, Endpoint.ACCOUNT, Operation.EMBEDDINGS)


@v1_router.post("/responses")
async def v1_responses(request: Request) -> Response:
    return await _dispatch(request, v1_endpoint(request), Operation.RESPONSES)


def _stored_response(request: Request, response_id: str) -> StoredResponse:
    record = _state(request).responses.get(response_id)
    if record is None:
        raise refusals.no_response(response_id)
    return record


@v1_router.get("/responses/{response_id}/input_items")
async def v1_response_input_items(request: Request) -> Response:
    response_id = request.path_params["response_id"]
    await _v1_gates(request)
    responses_store = _state(request).responses
    if not responses_store.has(response_id):
        raise refusals.no_response(response_id)
    query = request.query_params
    order, limit = _list_options(query)
    # ``before`` is taken and changes nothing, as it did live, alone or with ``after``.
    return _page_response(
        responses_store.input_items(response_id, limit=limit, order=order, after=query.get("after")), query
    )


@v1_router.post("/responses/{response_id}/cancel")
async def v1_cancel_response(request: Request) -> Response:
    response_id = request.path_params["response_id"]
    await _v1_gates(request)
    _stored_response(request, response_id)
    raise refusals.own_words(
        f"Response '{response_id}' is not in progress and cannot be cancelled.",
        code="response_not_in_progress",
    )


@v1_router.delete("/responses/{response_id}")
async def v1_delete_response(request: Request) -> Response:
    response_id = request.path_params["response_id"]
    await _v1_gates(request)
    state = _state(request)
    if not state.responses.delete(response_id):
        raise refusals.no_response(response_id)
    return JSONResponse(content={"id": response_id, "object": "response.deleted", "deleted": True})


@v1_router.get("/responses/{response_id}")
async def v1_get_response(request: Request) -> Response:
    response_id = request.path_params["response_id"]
    await _v1_gates(request)
    return JSONResponse(content=_stored_response(request, response_id).payload)


# Conversations: named lists of items that Responses requests read and append to.

MAX_CONVERSATION_ITEMS_PER_REQUEST = 20


async def _conversation_gates(request: Request) -> None:
    """The v1 gates, then the account's refusal: only a project serves conversations.

    A live account answered both creating and reading one as a path it does not have.
    """
    await _v1_gates(request)
    if not errors.from_project(request):
        raise refusals.not_served()


async def _conversation_body(request: Request) -> dict[str, Any]:
    """Run the conversation gates, then return the JSON object body."""
    await _conversation_gates(request)
    return await wire.read_json_body(request)


def _metadata(body: dict[str, Any]) -> dict[str, str]:
    metadata = body.get("metadata")
    if metadata is None:
        return {}
    if not wire.is_metadata(metadata):
        raise refusals.own_words("'metadata' must be an object of string keys and values.", param="metadata")
    return metadata


def _conversation_entries(body: dict[str, Any], *, required: bool) -> list[responses.Entry]:
    items = body.get("items")
    if items is None and not required:
        return []
    if isinstance(items, list) and len(items) > MAX_CONVERSATION_ITEMS_PER_REQUEST:
        raise refusals.own_words(
            f"At most {MAX_CONVERSATION_ITEMS_PER_REQUEST} items may be added at a time.", param="items"
        )
    if not isinstance(items, list):
        raise refusals.own_words("'items' must be an array of input items.", param="items")
    return responses.input_entries(items, "items") if items else []


MAX_PAGE = 100


def _list_options(query: Mapping[str, str]) -> tuple[str, int]:
    """A list route's ``order`` (default newest first) and ``limit`` (default 20, 0 to 100), checked in that order.

    The refusals are a live response's input_items replies of 15 December 2026,
    but for a negative limit, which follows the API's wording for other fields.
    """
    order = query.get("order", "desc")
    if order not in ("asc", "desc"):
        raise refusals.azure_words(
            f"Invalid value: '{order}'. Supported values are: 'asc' and 'desc'.",
            param="order",
            code="invalid_value",
        )
    raw = query.get("limit", "20")
    if re.fullmatch(r"-?[0-9]+", raw) is None:
        raise refusals.azure_words(
            "Invalid type for 'limit': expected an integer, but got a string value that could not be converted "
            "into an integer.",
            param="limit",
            code="invalid_type",
        )
    digits = raw.lstrip("-").lstrip("0") or "0"
    if raw.startswith("-") and digits != "0":
        raise refusals.azure_words(
            f"Invalid 'limit': integer below minimum value. Expected a value >= 0, but got -{digits} instead.",
            param="limit",
            code="integer_below_min_value",
        )
    # Compared by length first: int() refuses a very long run of digits.
    if len(digits) > len(str(MAX_PAGE)) or int(digits) > MAX_PAGE:
        raise refusals.azure_words(
            f"Invalid 'limit': integer above maximum value. Expected a value <= {MAX_PAGE}, but got {digits} instead.",
            param="limit",
            code="integer_above_max_value",
        )
    return order, int(digits)


def _page_response(page: Page | None, query: Mapping[str, str]) -> JSONResponse:
    """A page as a list; None is a page whose ``after`` named no item."""
    if page is None:
        raise refusals.azure_words(f"No item found with id '{query['after']}'", status=404, param="after")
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


def _conversation_missing(request: Request, conversation_id: str, *, items: bool = False) -> Refusal:
    """A project's refusal for a conversation that is not there."""
    return refusals.no_conversation(
        _state(request).config.name, errors.project_name(request), conversation_id, items=items
    )


@v1_router.post("/conversations")
async def v1_create_conversation(request: Request) -> Response:
    body = await _conversation_body(request)
    metadata = _metadata(body)
    entries = _conversation_entries(body, required=False)
    return JSONResponse(content=_state(request).conversations.create(metadata, entries))


@v1_router.get("/conversations/{conversation_id}")
async def v1_get_conversation(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    await _conversation_gates(request)
    resource = _state(request).conversations.get(conversation_id)
    if resource is None:
        raise _conversation_missing(request, conversation_id)
    return JSONResponse(content=resource)


@v1_router.post("/conversations/{conversation_id}")
async def v1_update_conversation(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    body = await _conversation_body(request)
    metadata = _metadata(body)
    resource = _state(request).conversations.set_metadata(conversation_id, metadata)
    if resource is None:
        raise _conversation_missing(request, conversation_id)
    return JSONResponse(content=resource)


@v1_router.delete("/conversations/{conversation_id}")
async def v1_delete_conversation(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    await _conversation_gates(request)
    if not _state(request).conversations.delete(conversation_id):
        raise _conversation_missing(request, conversation_id)
    return JSONResponse(content={"id": conversation_id, "object": "conversation.deleted", "deleted": True})


@v1_router.get("/conversations/{conversation_id}/items")
async def v1_list_conversation_items(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    await _conversation_gates(request)
    conversations = _state(request).conversations
    # A missing conversation outranks a malformed query.
    if conversations.get(conversation_id) is None:
        raise _conversation_missing(request, conversation_id, items=True)
    query = request.query_params
    order, limit = _list_options(query)
    return _page_response(
        conversations.page(conversation_id, limit=limit, order=order, after=query.get("after")), query
    )


@v1_router.post("/conversations/{conversation_id}/items")
async def v1_create_conversation_items(request: Request) -> Response:
    conversation_id = request.path_params["conversation_id"]
    body = await _conversation_body(request)
    entries = _conversation_entries(body, required=True)
    if not _state(request).conversations.append(conversation_id, entries):
        raise _conversation_missing(request, conversation_id)
    return _item_list([item for item, _ in entries])


@v1_router.get("/conversations/{conversation_id}/items/{item_id}")
async def v1_get_conversation_item(request: Request) -> Response:
    conversation_id, item_id = request.path_params["conversation_id"], request.path_params["item_id"]
    await _conversation_gates(request)
    conversations = _state(request).conversations
    item = conversations.item(conversation_id, item_id)
    if item is not None:
        return JSONResponse(content=item)
    if conversations.get(conversation_id) is None:
        raise _conversation_missing(request, conversation_id)
    raise refusals.own_words(f"Item with id '{item_id}' not found.", status=404, code="item_not_found")


@v1_router.delete("/conversations/{conversation_id}/items/{item_id}")
async def v1_delete_conversation_item(request: Request) -> Response:
    conversation_id, item_id = request.path_params["conversation_id"], request.path_params["item_id"]
    await _conversation_gates(request)
    conversations = _state(request).conversations
    if conversations.get(conversation_id) is None:
        raise _conversation_missing(request, conversation_id)
    resource = conversations.delete_item(conversation_id, item_id)
    if resource is None:
        raise refusals.own_words(f"Item with id '{item_id}' not found.", status=404, code="item_not_found")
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
    await _v1_gates(request)
    state = _state(request)
    data = [_model_payload(state, deployment) for deployment in state.config.deployments.values()]
    return JSONResponse(content={"object": "list", "data": data})


@v1_router.get("/models/{model_id}")
async def v1_get_model(request: Request) -> Response:
    model_id = request.path_params["model_id"]
    await _v1_gates(request)
    state = _state(request)
    deployment = state.config.deployment(model_id)
    if deployment is None:
        raise refusals.own_words(
            f"The model '{model_id}' does not exist or you do not have access to it. The simulator routes "
            "'model' to deployment names; check /foundry/management/deployments for the loaded set.",
            status=404,
            code="model_not_found",
        )
    return JSONResponse(content=_model_payload(state, deployment))


# --- Azure AI Model Inference ---------------------------------------------


@models_router.post("/chat/completions")
async def models_chat_completions(request: Request) -> Response:
    return await _dispatch(request, Endpoint.MODEL_INFERENCE, Operation.CHAT)


@models_router.post("/embeddings")
async def models_embeddings(request: Request) -> Response:
    return await _dispatch(request, Endpoint.MODEL_INFERENCE, Operation.EMBEDDINGS)
