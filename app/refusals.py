"""Which refusal an inference request gets.

A request arrives at one of four endpoints and asks for one of three
operations (GLOSSARY.md), and the two decide the body of a refusal. A check
raises a ``Refusal`` that says what was wrong; whoever serves the request asks
it for the ``reply``. Nothing else on the inference routes chooses a body:
tests/test_architecture.py holds them to that. app/errors.py builds the bodies.

Who words a refusal matters. ``azure_words`` are a live service's, and take the
shape the endpoint gives its own: a project's Responses adds a request id.
``own_words``, ``invalid`` and ``unsupported`` are the simulator's, for what it
does not do or what had not been recorded, and have no request id anywhere. On
Model Inference the last two take the shape Microsoft documents.
"""

from __future__ import annotations

from collections.abc import Callable
from enum import Enum
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from app import errors


class Endpoint(Enum):
    """Where an inference request can arrive."""

    DEPLOYMENT = "deployment"
    ACCOUNT = "account"
    PROJECT = "project"
    MODEL_INFERENCE = "model inference"


def v1_endpoint(request: Request) -> Endpoint:
    """The endpoint of a ``/openai/v1`` request, whose routes an account and its projects share."""
    return Endpoint.PROJECT if errors.from_project(request) else Endpoint.ACCOUNT


class Operation(Enum):
    """What an inference request asks for, as the request log names it."""

    CHAT = "chat.completions"
    EMBEDDINGS = "embeddings"
    RESPONSES = "responses"


Shape = Callable[[Endpoint, Operation | None], Response]


class Refusal(Exception):
    """A request that will not be served, raised by the check that found out why."""

    def __init__(self, shape: Shape, *, blocked: bool = False) -> None:
        super().__init__()
        self._shape = shape
        # Whether the prompt filter refused it, which the request log counts apart.
        self.blocked = blocked

    def reply(self, endpoint: Endpoint, operation: Operation | None = None) -> Response:
        """The refusal as ``endpoint`` sends it. ``operation`` is None on a route that reads or keeps stored state."""
        return self._shape(endpoint, operation)


def _always(build: Callable[..., Response], *args: Any, **options: Any) -> Refusal:
    """A refusal with one body, wherever it is sent from."""
    return Refusal(lambda endpoint, operation: build(*args, **options))


def _project_responses(endpoint: Endpoint, operation: Operation | None) -> bool:
    return endpoint is Endpoint.PROJECT and operation is Operation.RESPONSES


# --- A parameter ----------------------------------------------------------


def azure_words(
    message: str,
    *,
    param: str | None = None,
    code: str | None = None,
    status: int = 400,
    metered: bool = False,
    account_only: bool = False,
) -> Refusal:
    """A refusal worded as a live one.

    ``metered`` marks one recorded with the deployment's rate headers.
    ``account_only`` marks one the simulator words as the account does on a
    project too, where live answered differently (docs/LIVE-VERIFICATION-BACKLOG-2026-12-12.md, section 11).
    """

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _project_responses(endpoint, operation) and not account_only:
            return errors.project_openai_error(status, message, param=param, code=code)
        return errors.openai_error(status, message, param=param, code=code, metered=metered)

    return Refusal(shape)


def own_words(message: str, *, param: str | None = None, code: str | None = None, status: int = 400) -> Refusal:
    """A refusal in the simulator's words, in the OpenAI shape on every endpoint."""
    return _always(errors.openai_error, status, message, param=param, code=code)


def invalid(message: str, param: str) -> Refusal:
    """A value the simulator does not take, in its own words."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if endpoint is Endpoint.MODEL_INFERENCE:
            return _documented("invalid_parameter", param, message)
        return errors.openai_error(400, message, param=param)

    return Refusal(shape)


def unsupported(param: str, value: Any) -> Refusal:
    """A parameter the simulator does not act on, refused rather than ignored."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if endpoint is Endpoint.MODEL_INFERENCE:
            named = param == "response_format" and isinstance(value, dict) and isinstance(value.get("type"), str)
            return _documented("parameter_not_supported", param, value["type"] if named else value)
        message = f"The parameter '{param}' is not supported by the simulator."
        return errors.openai_error(400, message, param=param, code="parameter_not_supported")

    return Refusal(shape)


def _documented(code: str, param: str, value: Any) -> Response:
    message = "One of the parameters contain invalid values."
    return errors.model_inference_error(422, code, message, location=[param], input_value=value)


def unreadable(message: str) -> Refusal:
    """A body that is not a JSON object."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if endpoint is Endpoint.MODEL_INFERENCE:
            return errors.model_inference_error(400, "invalid_request", message)
        return errors.openai_error(400, message)

    return Refusal(shape)


def wrong_input_type(kind: str) -> Refusal:
    """A Responses ``input`` that is neither text nor a list; ``kind`` names what it was."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if endpoint is Endpoint.PROJECT:
            return errors.project_invalid_payload("Required discriminator 'input' is missing or not a string", "input")
        message = f"Invalid type for 'input': expected one of a string or array of input items, but got {kind} instead."
        return errors.openai_error(400, message, param="input", code="invalid_type")

    return Refusal(shape)


# --- The credential, the path and the deployment --------------------------


def unauthorized(failure: Any) -> Refusal:
    return _always(errors.auth_failure, failure)


def not_served() -> Refusal:
    """A path, method or api-version the account does not have."""
    return _always(errors.resource_not_found)


def no_project_embeddings() -> Refusal:
    return _always(errors.project_route_not_found)


def model_required(message: str) -> Refusal:
    """Model Inference could not choose a deployment for a request that names none."""
    return _always(errors.model_inference_error, 422, "missing_required_parameter", message, location=["model"])


def model_not_a_name() -> Refusal:
    """A Model Inference ``model`` that is not text. Live embeddings looked it up as a name and found no deployment."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is Operation.EMBEDDINGS:
            return errors.v1_deployment_not_found(embeddings=True)
        return errors.missed_model_deployment()

    return Refusal(shape)


def no_deployment(name: str) -> Refusal:
    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if endpoint is Endpoint.DEPLOYMENT:
            return errors.deployment_not_found(name)
        if _project_responses(endpoint, operation):
            return errors.project_openai_error(404, errors.V1_DEPLOYMENT_NOT_FOUND, code="DeploymentNotFound")
        return errors.v1_deployment_not_found(embeddings=operation is Operation.EMBEDDINGS)

    return Refusal(shape)


# --- The deployment's limits and filter -----------------------------------


def rate_limited(admission: Any, model: str) -> Refusal:
    """A spent rate limit. Deployment and Model Inference routes have a body of the simulator's own."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is Operation.RESPONSES:
            return errors.responses_rate_limit(admission)
        if endpoint in (Endpoint.DEPLOYMENT, Endpoint.MODEL_INFERENCE):
            return errors.deployment_rate_limit(admission)
        if operation is Operation.EMBEDDINGS:
            return errors.embeddings_rate_limit(admission, model)
        return errors.chat_rate_limit(admission, model)

    return Refusal(shape)


def prompt_blocked(results: dict[str, Any]) -> Refusal:
    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is Operation.RESPONSES:
            return errors.responses_content_filter_error(results)
        if endpoint is Endpoint.MODEL_INFERENCE:
            return errors.model_inference_content_filter_error()
        return errors.content_filter_error(results)

    return Refusal(shape, blocked=True)


# --- Stored responses and conversations -----------------------------------


def no_response(response_id: str) -> Refusal:
    return _always(errors.response_not_found, response_id)


def no_conversation_to_continue(conversation_id: str) -> Refusal:
    """A Responses request that names a conversation nobody made."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if endpoint is not Endpoint.PROJECT:
            return errors.conversation_not_found(conversation_id)
        message = f"Conversation with id '{conversation_id}' not found."
        return errors.project_openai_error(400, message, param="conversation", code="conversation_not_found")

    return Refusal(shape)


def no_conversation(resource: str, project: str, conversation_id: str, *, items: bool = False) -> Refusal:
    """A conversation route's refusal; only a project has those routes. ``items`` is set where its items were listed."""
    return _always(errors.project_conversation_missing, resource, project, conversation_id, items=items)


# --- What only a project checks -------------------------------------------


def project_invalid_payload(message: str, param: str, *, numbered: bool = False) -> Refusal:
    return _always(errors.project_invalid_payload, message, param, numbered=numbered)


def project_malformed_conversation(conversation_id: str) -> Refusal:
    return _always(errors.project_malformed_conversation, conversation_id)
