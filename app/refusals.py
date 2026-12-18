"""Which refusal an inference request gets.

A request arrives at one of four endpoints and asks for one of three
operations (GLOSSARY.md), and the two decide the body of a refusal. A check
raises a ``Refusal`` that says what was wrong; whoever serves the request asks
it for the ``reply``. Nothing else on the inference routes chooses a body:
tests/test_architecture.py holds them to that. app/errors.py builds the bodies.

Most are worded as a live service worded them
(tests/fixtures/live_refusals.json). A project's Responses has two bodies: its
own ``invalid_payload`` for a value of the wrong type, and the model service's
error with a request id for a value that is out of bounds.
``own_words``, ``invalid`` and ``unsupported`` are the simulator's, for what it
does not do or what has not been recorded, and have no request id.

Chat is worded by the model's ``Publisher`` as well. Three were recorded, one
model each, and no two refuse alike: an Azure OpenAI model in OpenAI's words on
every endpoint, Mistral-Large-3 with a 422 on Model Inference, and
Phi-4-mini-instruct with a 422 on the account too.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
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


class Publisher(Enum):
    """Whose model a chat deployment serves, for the publishers whose refusals were recorded."""

    AZURE_OPENAI = "Azure OpenAI"
    # Also what a publisher nobody recorded is taken for: it refuses more than Phi does.
    MISTRAL = "Mistral"
    PHI = "Phi"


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


def _model_inference_chat(endpoint: Endpoint, operation: Operation | None) -> bool:
    return endpoint is Endpoint.MODEL_INFERENCE and operation is Operation.CHAT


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
) -> Refusal:
    """A refusal worded as a live one. ``metered`` marks one recorded with the deployment's rate headers."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _project_responses(endpoint, operation):
            return errors.project_openai_error(status, message, param=param, code=code)
        return errors.openai_error(status, message, param=param, code=code, metered=metered)

    return Refusal(shape)


def own_words(message: str, *, param: str | None = None, code: str | None = None, status: int = 400) -> Refusal:
    """A refusal in the simulator's words, in the OpenAI shape on every endpoint."""
    return _always(errors.openai_error, status, message, param=param, code=code)


def invalid(message: str, param: str) -> Refusal:
    """A value the simulator does not take, in its own words."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _model_inference_chat(endpoint, operation):
            return errors.model_input_error([{"type": "value_error", "loc": _location(param), "msg": message}])
        return errors.openai_error(400, message, param=param)

    return Refusal(shape)


def unsupported(param: str, value: Any) -> Refusal:
    """A parameter the simulator does not act on, refused rather than ignored."""
    message = f"The parameter '{param}' is not supported by the simulator."

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _model_inference_chat(endpoint, operation):
            detail = {"type": "value_error", "loc": _location(param), "msg": message, "input": value}
            return errors.model_input_error([detail])
        return errors.openai_error(400, message, param=param, code="parameter_not_supported")

    return Refusal(shape)


def _location(param: str) -> list[str | int]:
    """``messages.0.role`` as Model Inference names the place: ["body", "messages", 0, "role"]."""
    return ["body", *(int(part) if part.isdigit() else part for part in param.split("."))]


def unknown_field(
    field: str, value: Any, *, publisher: Publisher = Publisher.AZURE_OPENAI, reasons: bool = True
) -> Refusal:
    """A field the service does not know. ``reasons`` is unset for a chat model that does not reason."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _model_inference_chat(endpoint, operation):
            return errors.model_extra_input(field, value)
        if operation is Operation.CHAT and publisher is not Publisher.AZURE_OPENAI:
            message = f"Unrecognized request argument supplied: {field}"
            return errors.model_argument_error("unrecognized_request_argument", message)
        if operation is Operation.CHAT and not reasons:
            # gpt-4o-mini's words, where a reasoning model sent the ones below.
            return errors.openai_error(400, f"Unrecognized request argument supplied: {field}")
        message = f"Unknown parameter: '{field}'."
        if _project_responses(endpoint, operation):
            return errors.project_openai_error(400, message, param=field, code="unknown_parameter")
        return errors.openai_error(400, message, param=field, code="unknown_parameter")

    return Refusal(shape)


def _server_refuses(publisher: Publisher, endpoint: Endpoint, operation: Operation | None) -> bool:
    """Whether the model's own server refuses a chat value, with a 422: Phi's on every endpoint, Mistral's on one."""
    return operation is Operation.CHAT and (publisher is Publisher.PHI or endpoint is Endpoint.MODEL_INFERENCE)


def _openai_chat(publisher: Publisher, operation: Operation | None) -> bool:
    return operation is Operation.CHAT and publisher is Publisher.AZURE_OPENAI


def messages_not_a_list(messages: Any, message: str, publisher: Publisher) -> Refusal:
    """Chat ``messages`` that are not a list; ``message`` is the simulator's, for where live's is not recorded."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _server_refuses(publisher, endpoint, operation):
            detail = {"type": "list_type", "loc": ["body", "messages"], "msg": "Input should be a valid list"}
            return errors.model_input_error([{**detail, "input": messages}])
        if _openai_chat(publisher, operation):
            return _invalid_type("messages", "an array of objects", messages)
        return errors.openai_error(400, message, param="messages")

    return Refusal(shape)


def no_messages(message: str, publisher: Publisher) -> Refusal:
    """Chat ``messages`` that are an empty list; ``message`` as in ``messages_not_a_list``."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _openai_chat(publisher, operation):
            words = "Invalid 'messages': empty array. Expected an array with minimum length 1, but got an empty array instead."
            return errors.openai_error(400, words, param="messages", code="empty_array")
        if publisher is Publisher.PHI and operation is Operation.CHAT:
            # Recorded on Model Inference only.
            return errors.model_argument_error("invalid_request_error", "[] is too short - 'messages'")
        return invalid(message, "messages").reply(endpoint, operation)

    return Refusal(shape)


# The roles an Azure OpenAI model listed, in its order.
OPENAI_ROLES = ("system", "assistant", "user", "function", "tool", "developer")


def unknown_role(index: int, role: Any, message: str, publisher: Publisher) -> Refusal:
    """The ``role`` of message ``index`` that is none of the known ones; ``message`` as in ``messages_not_a_list``."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _server_refuses(publisher, endpoint, operation):
            known = "'system', 'user', 'assistant' or 'tool'"
            detail = {"type": "enum", "loc": ["body", "messages", index, "role"], "msg": f"Input should be {known}"}
            return errors.model_input_error([{**detail, "input": role, "ctx": {"expected": known}}])
        if _openai_chat(publisher, operation) and isinstance(role, str):
            return invalid_value(role, OPENAI_ROLES, f"messages[{index}].role").reply(endpoint, operation)
        return errors.openai_error(400, message, param=f"messages.{index}.role")

    return Refusal(shape)


def not_a_boolean(param: str, value: Any, message: str, publisher: Publisher) -> Refusal:
    """A chat flag that is not true or false; ``message`` as in ``messages_not_a_list``."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if publisher is Publisher.PHI and operation is Operation.CHAT:
            words = "Input should be a valid boolean, unable to interpret input"
            detail = {"type": "bool_parsing", "loc": ["body", param], "msg": words, "input": value}
            return errors.model_input_error([detail])
        if _openai_chat(publisher, operation):
            return _invalid_type(param, "a boolean", value)
        return invalid(message, param).reply(endpoint, operation)

    return Refusal(shape)


def _plain(number: float) -> str:
    """2.0 as chat wrote it in a sentence: 2."""
    return f"{number:g}"


def out_of_range(
    field: str, value: float, low: float, high: float, *, publisher: Publisher = Publisher.AZURE_OPENAI
) -> Refusal:
    """A number outside ``low`` to ``high``; ``publisher`` matters to chat alone."""
    above = value > high

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if publisher is Publisher.PHI and operation is Operation.CHAT:
            # Only a value above the highest was recorded; the other is the same validator's.
            kind, key, bound = ("less_than_equal", "le", high) if above else ("greater_than_equal", "ge", low)
            words = f"Input should be {'less' if above else 'greater'} than or equal to {_plain(bound)}"
            detail = {"type": kind, "loc": ["body", field], "msg": words, "input": value, "ctx": {key: float(bound)}}
            return errors.model_input_error([detail])
        if operation is Operation.CHAT and publisher is Publisher.MISTRAL:
            message = (
                "Model does not support request parameter value supplied: "
                f"'{field}' must be in the range [{low} and {high}]."
            )
            return errors.model_argument_error("unsupported_request_value", message)
        if operation is Operation.EMBEDDINGS:
            return errors.openai_error(400, f"'{field}' must be between {low} and {high}.", param=field)
        # Only a value above the highest was recorded. Chat wrote the bound as 2 and Responses as 2.0.
        written = _plain if operation is Operation.CHAT else str
        side, code, bound = ("below minimum", "below_min", f">= {written(low)}")
        if above:
            side, code, bound = ("above maximum", "above_max", f"<= {written(high)}")
        message = f"Invalid '{field}': decimal {side} value. Expected a value {bound}, but got {value} instead."
        return azure_words(message, param=field, code=f"decimal_{code}_value").reply(endpoint, operation)

    return Refusal(shape)


def invalid_value(value: str, supported: Sequence[str], param: str) -> Refusal:
    """Text that is none of the ``supported`` values, which are listed in live's order."""
    quoted = [f"'{name}'" for name in supported]
    listed = " and ".join(quoted) if len(quoted) < 3 else f"{', '.join(quoted[:-1])}, and {quoted[-1]}"
    message = f"Invalid value: '{value}'. Supported values are: {listed}."
    return azure_words(message, param=param, code="invalid_value")


def invalid_service_tier(value: Any, supported: Sequence[str]) -> Refusal:
    """A Responses ``service_tier`` that is none of the ``supported`` ones."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _project_responses(endpoint, operation):
            return errors.project_invalid_payload(_discriminator("service_tier"), "service_tier")
        if not isinstance(value, str):
            return errors.openai_error(400, "'service_tier' must be a string.", param="service_tier")
        return invalid_value(value, supported, "service_tier").reply(endpoint, operation)

    return Refusal(shape)


# --- A value of the wrong type --------------------------------------------


def _kind(value: Any) -> str:
    """A JSON value's type with its article, as an invalid_type message names it."""
    kinds = {str: "a string", int: "an integer", float: "a decimal", list: "an array", dict: "an object"}
    return {**kinds, bool: "a boolean", type(None): "null"}[type(value)]


def _project_kind(value: Any) -> str:
    """The same as a project names it. String and Number were recorded; the rest are the same parser's names."""
    if isinstance(value, bool):
        return str(value)
    kinds = {str: "String", int: "Number", float: "Number", list: "Array", dict: "Object"}
    return {**kinds, type(None): "Null"}[type(value)]


def _discriminator(name: str) -> str:
    return f"Required discriminator '{name}' is missing or not a string"


def wrong_type(param: str, value: Any, expected: str) -> Refusal:
    """A value that should have been ``expected``, "boolean" or "string"."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is not Operation.RESPONSES:
            # Not recorded.
            return errors.openai_error(400, f"'{param}' must be a {expected}.", param=param)
        if endpoint is Endpoint.PROJECT:
            return errors.project_invalid_payload(f"Expected {expected}, got {_project_kind(value)}", param)
        return _invalid_type(param, f"a {expected}", value)

    return Refusal(shape)


def _invalid_type(param: str, expected: str, value: Any) -> Response:
    message = f"Invalid type for '{param}': expected {expected}, but got {_kind(value)} instead."
    return errors.openai_error(400, message, param=param, code="invalid_type")


def wrong_strict(param: str, value: Any) -> Refusal:
    """A tool's or format's ``strict`` that is not a boolean."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _project_responses(endpoint, operation):
            return errors.project_invalid_payload(_discriminator("strict"), param)
        return _invalid_type(param, "a boolean", value)

    return Refusal(shape)


def unknown_project_effort() -> Refusal:
    """A reasoning effort a project does not know, which it checks before the model does."""
    return _always(errors.project_invalid_payload, _discriminator("effort"), "reasoning.effort")


def wrong_input_type(value: Any) -> Refusal:
    """A Responses ``input`` that is neither text nor a list."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if endpoint is Endpoint.PROJECT:
            return errors.project_invalid_payload(_discriminator("input"), "input")
        return _invalid_type("input", "one of a string or array of input items", value)

    return Refusal(shape)


def not_an_item(field: str, value: Any) -> Refusal:
    """An entry in a list of input items that is not an object."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is not Operation.RESPONSES:
            # A conversation's items; not recorded.
            return errors.openai_error(400, f"'{field}' must be an input item object.", param=field)
        if endpoint is Endpoint.PROJECT:
            return errors.project_invalid_payload("The provided data does not match the expected schema", "")
        return _invalid_type(field, "an input item", value)

    return Refusal(shape)


def unreadable(problem: Exception) -> Refusal:
    """A body that is not JSON. What was wrong with it is this parser's wording, not the service's."""
    found, line, column, position = str(problem), 1, 1, 0
    if isinstance(problem, json.JSONDecodeError):
        found, line, column, position = problem.msg, problem.lineno, problem.colno, problem.pos

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is None:
            # A conversation's body; not recorded.
            return errors.openai_error(400, "Request body must be valid JSON.")
        if operation is Operation.EMBEDDINGS and endpoint is Endpoint.DEPLOYMENT:
            detail = {"type": "json_invalid", "loc": ("body", position), "msg": "JSON decode error", "input": {}}
            # A Python list as text, as live sent it.
            return errors.openai_error(400, str([{**detail, "ctx": {"error": found}}]), metered=True)
        if operation is Operation.EMBEDDINGS:
            # The body should have named the deployment.
            return errors.v1_deployment_not_found(embeddings=True)
        if _project_responses(endpoint, operation):
            return errors.project_unreadable(
                f"{found}. Path: $ | LineNumber: {line - 1} | BytePositionInLine: {position}."
            )
        return errors.unparsed_body(f"{found}. Path '', line {line}, position {column - 1}.")

    return Refusal(shape)


def not_an_object(body: Any) -> Refusal:
    """A body that is JSON but not an object. Recorded for a list and for text, on the account and a project."""
    message = "Request body must be a JSON object."

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is None or endpoint is Endpoint.DEPLOYMENT:
            # Not recorded.
            return errors.openai_error(400, message)
        if operation is Operation.EMBEDDINGS:
            # The body should have named the deployment.
            return errors.v1_deployment_not_found(embeddings=True)
        if _project_responses(endpoint, operation):
            return errors.project_invalid_payload(f"Expected object, got {_project_kind(body)}", "")
        return errors.bare_error(message)

    return Refusal(shape)


# --- The credential, the path and the deployment --------------------------


def unauthorized(failure: Any) -> Refusal:
    return _always(errors.auth_failure, failure)


def not_served() -> Refusal:
    """A path, method or api-version the account does not have."""
    return _always(errors.resource_not_found)


def no_project_embeddings() -> Refusal:
    return _always(errors.project_route_not_found)


def no_model() -> Refusal:
    """A ``model`` that is absent or is not text."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is Operation.EMBEDDINGS:
            return errors.v1_deployment_not_found(embeddings=True)
        if _project_responses(endpoint, operation):
            message = "Missing required parameter: 'model'."
            return errors.project_openai_error(400, message, param="model", code="missing_required_parameter")
        return errors.missed_model_deployment()

    return Refusal(shape)


def no_deployment() -> Refusal:
    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _project_responses(endpoint, operation):
            return errors.project_openai_error(404, errors.V1_DEPLOYMENT_NOT_FOUND, code="DeploymentNotFound")
        return errors.v1_deployment_not_found(embeddings=operation is Operation.EMBEDDINGS)

    return Refusal(shape)


def wrong_operation(model: str) -> Refusal:
    """A deployment whose ``model`` does not do what was asked of it."""

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if operation is Operation.EMBEDDINGS:
            return errors.embeddings_unsupported(model)
        if _project_responses(endpoint, operation):
            return errors.project_openai_error(400, "This model is not supported by Responses API.")
        return errors.operation_unsupported()

    return Refusal(shape)


# --- The deployment's limits and filter -----------------------------------


def rate_limited(admission: Any, model: str, api_version: str | None = None) -> Refusal:
    """A spent rate limit: chat's body for all but embeddings and a project's Responses.

    ``api_version`` is the request's, which embeddings named on the deployment endpoint.
    """

    def shape(endpoint: Endpoint, operation: Operation | None) -> Response:
        if _project_responses(endpoint, operation):
            return errors.responses_rate_limit(admission)
        if operation is not Operation.EMBEDDINGS:
            return errors.chat_rate_limit(admission, model)
        if endpoint is Endpoint.MODEL_INFERENCE:
            return errors.model_inference_embeddings_rate_limit(admission)
        return errors.embeddings_rate_limit(admission, model, api_version if endpoint is Endpoint.DEPLOYMENT else None)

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
