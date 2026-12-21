"""Azure-shaped error payload helpers.

Each helper mirrors the wire shape the corresponding real Azure service
returns so client code and gateway policies exercised against the simulator
handle the same failure bodies they would see in Azure. Which one an inference
request gets is decided in app/refusals.py.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# How far a refused request got decides which of the service's headers its reply has (app/wire.py:name_service,
# app/routes/inference.py:_answer). A refusal that is none of these has x-request-id and x-ms-region, and no rate
# headers: live sent a 400 for an invalid request without them.


class Unserved(JSONResponse):
    """A refusal for what the account has no route for. The recorded ones had neither x-request-id nor x-ms-region."""


class Unnumbered(JSONResponse):
    """A refusal recorded with x-ms-region and no x-request-id."""


class Metered(JSONResponse):
    """A refusal recorded with the deployment's rate headers, as an answer has them."""


class MeteredUnnumbered(Metered, Unnumbered):
    """One recorded with the rate headers and x-ms-region, and no x-request-id."""


def openai_error(
    status_code: int,
    message: str,
    *,
    code: str | None = None,
    error_type: str | None = "invalid_request_error",
    param: str | None = None,
    metered: bool = False,
) -> JSONResponse:
    """OpenAI-style error envelope used by chat completions, embeddings and Responses."""
    body: dict[str, Any] = {"error": {"message": message, "type": error_type, "param": param, "code": code}}
    return (Metered if metered else JSONResponse)(status_code=status_code, content=body)


def azure_resource_error(status_code: int, code: str, message: str) -> JSONResponse:
    """Azure resource-style error envelope (auth failures, missing api-version)."""
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
        headers={"x-ms-error-code": code},
    )


def resource_not_found() -> JSONResponse:
    """The account's 404 for what it has no route for: a path, a method or an api-version (15 December 2026)."""
    return Unserved(status_code=404, content={"error": {"code": "404", "message": "Resource not found"}})


# ASCII digits only: "\d" alone takes every script's, and the date is then compared as text.
_DATED_VERSION = re.compile(r"(\d{4}-\d{2}-\d{2})(-preview)?", re.ASCII)


def api_version_unserved(version: str | None, earliest: str) -> bool:
    """Whether ``version`` is absent, not a date, older than the surface's first, or still to come.

    Azure keeps a list of versions per surface. The simulator does not copy
    it, so a past date that was never released is taken.
    """
    dated = _DATED_VERSION.fullmatch(version or "")
    return dated is None or not earliest <= dated.group(1) <= datetime.now(UTC).date().isoformat()


# The one version the ``/models`` routes took.
MODEL_INFERENCE_API_VERSION = "2024-05-01-preview"

V1_DEPLOYMENT_NOT_FOUND = (
    "The API deployment for this resource does not exist. If you created the deployment within the last "
    "5 minutes, please wait a moment and try again."
)


def missed_model_deployment() -> JSONResponse:
    """The 400 for a ``model`` that is absent or is not a name (15 and 17 December 2026)."""
    error = {"type": "invalid_request_error", "message": "Missed model deployment"}
    return Unnumbered(status_code=400, content={"error": error})


def bare_error(message: str) -> JSONResponse:
    """The 400 of a chat or account Responses body refused before a model was chosen: a type and a message."""
    return Unnumbered(status_code=400, content={"error": {"type": "invalid_request_error", "message": message}})


def unparsed_body(problem: str) -> JSONResponse:
    """The 400 for a chat or account Responses body that is not JSON (17 December 2026)."""
    return bare_error(f"Failed to parse request body as json with error: {problem}")


def operation_unsupported() -> JSONResponse:
    """The 400 for chat or Responses on an embeddings deployment (17 December 2026)."""
    return Unnumbered(status_code=400, content={"error": {"message": "The requested operation is unsupported."}})


def embeddings_unsupported(model: str) -> JSONResponse:
    """The 400 for embeddings on a chat deployment (17 December 2026)."""
    message = (
        f"The embeddings operation does not work with the specified model, {model}. Please choose different model and "
        "try again. You can learn more about which models can be used with each operation here: "
        "https://go.microsoft.com/fwlink/?linkid=2197993."
    )
    return Unnumbered(status_code=400, content={"error": {"code": "OperationNotSupported", "message": message}})


def v1_deployment_not_found(*, embeddings: bool = False) -> JSONResponse:
    """The 404 every endpoint answered for a name with no deployment, but for a project's Responses.

    Chat and Responses add ``type``; embeddings did not. Neither sent x-ms-error-code.
    """
    error = {"code": "DeploymentNotFound", "message": V1_DEPLOYMENT_NOT_FOUND}
    if not embeddings:
        error = {"type": "invalid_request_error", **error}
    return Unnumbered(status_code=404, content={"error": error})


# --- Project endpoint (/api/projects/<project>/openai/v1/...) --------------
#
# app/main.py:ProjectEndpointAlias marks a request that came in under a project
# prefix, with the project's name, before it drops the prefix. These are the
# bodies a project was recorded sending that an account did not;
# app/refusals.py decides when one is sent.
PROJECT_ROUTE = "foundry_project_route"


def from_project(request: Request) -> bool:
    """Whether the request was sent to a Foundry project endpoint rather than the account's."""
    return bool(getattr(request.state, PROJECT_ROUTE, False))


def project_name(request: Request) -> str:
    """The project a request was sent to; only for one that was."""
    return getattr(request.state, PROJECT_ROUTE)


def project_openai_error(
    status_code: int, message: str, *, param: str | None = None, code: str | None = None
) -> JSONResponse:
    """A Responses refusal both endpoints word alike, as a project sends it: with a request id in the error."""
    error = {"message": message, "type": "invalid_request_error", "param": param, "code": code}
    return JSONResponse(status_code=status_code, content={"error": {**error, "request_id": uuid.uuid4().hex}})


def project_invalid_payload(message: str, param: str, *, numbered: bool = False) -> JSONResponse:
    """The project's own validation failure: ``invalid_payload`` with one ValidationError detail.

    ``numbered`` is set for the one recorded with an x-request-id, a malformed previous response id.
    """
    request_id = uuid.uuid4().hex
    return (JSONResponse if numbered else Unnumbered)(
        status_code=400,
        media_type="application/json; charset=utf-8",
        content={
            "error": {
                "code": "invalid_payload",
                "message": f"{message} [Request ID: {request_id}]",
                "param": param,
                "type": "invalid_request_error",
                "details": [
                    {"code": "ValidationError", "message": message, "param": param, "type": "error", "details": []}
                ],
                "additionalInfo": {"request_id": request_id},
            }
        },
    )


def project_unreadable(problem: str) -> JSONResponse:
    """The project's 400 for a Responses body that is not JSON."""
    request_id = uuid.uuid4().hex
    missing = "The createResponseRequest field is required."
    return Unnumbered(
        status_code=400,
        media_type="application/json; charset=utf-8",
        content={
            "error": {
                "code": "invalid_payload",
                "message": f"Invalid payload: {problem}",
                "param": "$",
                "type": "invalid_request_error",
                "details": [
                    {"code": "ValidationError", "message": message, "param": param, "type": "error", "details": []}
                    for message, param in ((problem, "$"), (missing, "createResponseRequest"))
                ],
                "additionalInfo": {"request_id": request_id},
            }
        },
    )


def project_malformed_conversation(conversation_id: str) -> JSONResponse:
    """The project's 400 for a conversation id it cannot read."""
    request_id = uuid.uuid4().hex
    return JSONResponse(
        status_code=400,
        media_type="application/json; charset=utf-8",
        content={
            "error": {
                "code": "bad_request",
                "message": (
                    f"Invalid conversation id '{conversation_id}', Malformed identifier. [Request ID: {request_id}]"
                ),
                "type": "invalid_request_error",
                "details": [],
                "additionalInfo": {"request_id": request_id},
            }
        },
    )


def project_conversation_missing(resource: str, project: str, conversation_id: str, *, items: bool) -> JSONResponse:
    """The project's answer for a conversation it cannot read or does not have, as recorded on 15 December 2026."""
    request_id = uuid.uuid4().hex
    tail = f" [Request ID: {request_id}]"
    error: dict[str, Any]
    if re.fullmatch(r"conv_[0-9A-Za-z]{16,}", conversation_id) is None:
        status, message, param = 400, "Malformed identifier.", f"conversationId{{{conversation_id}}}"
        detail = {"code": "ValidationError", "message": message, "param": param, "type": "error", "details": []}
        error = {"code": "invalid_parameters", "param": param, "type": "invalid_request_error", "details": [detail]}
    else:
        status, message = 404, f"Conversation '{conversation_id}' not found"
        if items:
            message = f"Conversation with ID {conversation_id} not found in project {resource}@{project}@AML"
        error = {"code": "not_found", "type": "error", "details": []}
    return JSONResponse(
        status_code=status,
        media_type="application/json; charset=utf-8",
        content={"error": {**error, "message": message + tail, "additionalInfo": {"request_id": request_id}}},
    )


def project_path_not_found() -> Response:
    """A project's 404 for a path it does not know: no body, and no type (15 December 2026)."""
    return Response(status_code=404)


def project_route_not_found() -> JSONResponse:
    """What a project endpoint answers for embeddings, which only an account has (15 December 2026)."""
    return JSONResponse(
        status_code=404,
        media_type="application/problem+json; charset=utf-8",
        content={
            "type": "https://tools.ietf.org/html/rfc9110#section-15.5.5",
            "title": "Not Found",
            "status": 404,
            "traceId": f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-00",
        },
    )


def unauthorized() -> JSONResponse:
    # What a live /openai/v1 route returned for no credential (11 December 2026) and for a token that is
    # not a JWT (15 December). Neither sent x-ms-error-code.
    message = (
        "Access denied due to invalid subscription key or wrong API endpoint. Make sure to provide a "
        "valid key for an active subscription and use a correct regional API endpoint for your resource."
    )
    return JSONResponse(status_code=401, content={"error": {"code": "401", "message": message}})


def responses_content_filter_error(content_filter_result: dict[str, Any]) -> JSONResponse:
    """The 400 a live Responses API returned for a blocked prompt on 11 December 2026.

    Microsoft's docs show only ``code`` and ``message``
    (https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses).
    The live body also had offsets and a request id, which are left out.
    """
    return Metered(
        status_code=400,
        content={
            "error": {
                "message": (
                    "The response was filtered due to the prompt triggering Azure OpenAI’s content management "
                    "policy. Please modify your prompt and retry. To learn more about our content filtering "
                    "policies please read our documentation: https://go.microsoft.com/fwlink/?linkid=2198766"
                ),
                "type": "invalid_request_error",
                "param": "prompt",
                "code": "content_filter",
                "content_filters": [
                    {
                        "blocked": True,
                        "source_type": "prompt",
                        "content_filter_raw": [],
                        "content_filter_results": content_filter_result,
                    }
                ],
                "innererror": {"code": "ContentFiltered"},
            }
        },
    )


def auth_failure(failure: Any) -> JSONResponse:
    """Azure OpenAI 401 for a rejected credential, keeping key/token/role distinct."""
    if failure.kind == "key":
        return unauthorized()
    if failure.kind == "role":
        # Live role refusals (tests/fixtures/live_v1.json, no-role captures) sent no x-ms-error-code.
        return JSONResponse(status_code=401, content={"error": {"code": failure.code, "message": failure.message}})
    # A live Responses route answered a malformed token this way on 15 December 2026, with no x-ms-error-code.
    return JSONResponse(status_code=401, content={"statusCode": 401, "message": failure.message})


def model_inference_content_filter_error() -> JSONResponse:
    """The 400 Microsoft documents for a blocked prompt on the ``/models`` routes."""
    return Unnumbered(
        status_code=400,
        content={
            "status": 400,
            "code": "content_filter",
            "message": "The response was filtered",
            "param": "messages",
            "type": None,
        },
        headers={"x-ms-error-code": "content_filter"},
    )


def content_filter_error(content_filter_result: dict[str, Any]) -> JSONResponse:
    """The documented Azure OpenAI 400 returned when the prompt trips the content filter."""
    return Unnumbered(
        status_code=400,
        content={
            "error": {
                "message": (
                    "The response was filtered due to the prompt triggering Azure OpenAI's content "
                    "management policy. Please modify your prompt and retry. To learn more about our "
                    "content filtering policies please read our documentation: "
                    "https://go.microsoft.com/fwlink/?linkid=2198766"
                ),
                "type": None,
                "param": "prompt",
                "code": "content_filter",
                "status": 400,
                "innererror": {
                    "code": "ResponsibleAIPolicyViolation",
                    "content_filter_result": content_filter_result,
                },
            }
        },
    )


def content_safety_error(status_code: int, code: str, message: str) -> JSONResponse:
    """Azure AI Content Safety error envelope."""
    return azure_resource_error(status_code, code, message)


def language_error(status_code: int, code: str, message: str, *, inner_code: str | None = None) -> JSONResponse:
    """Azure AI Language error envelope (``error`` with optional ``innererror``)."""
    error: dict[str, Any] = {"code": code, "message": message}
    if inner_code is not None:
        error["innererror"] = {"code": inner_code, "message": message}
    return JSONResponse(status_code=status_code, content={"error": error}, headers={"x-ms-error-code": code})


# --- A chat model that is not Azure OpenAI's, recorded on 17 December 2026 for Mistral-Large-3 ---
#
# Microsoft documents another 422 for Model Inference: ``status``, ``code``, ``detail`` and ``message`` with no
# ``error`` around them. The live one was this.


def model_input_error(details: list[dict[str, Any]]) -> JSONResponse:
    """Model Inference chat's 422 for a value the model's server refused; each detail names one."""
    error = {"code": "Invalid input", "status": 422, "message": "invalid input error", "details": details}
    return Metered(status_code=422, content={"error": error})


def model_extra_input(field: str, value: Any) -> JSONResponse:
    """The same for a field it does not know, whose details are JSON in the message."""
    detail = {"type": "extra_forbidden", "loc": ["body", field], "msg": "Extra inputs are not permitted"}
    message = json.dumps({"detail": [{**detail, "input": value}]}, separators=(",", ":"))
    return Metered(status_code=422, content={"error": {"code": "Invalid input", "message": message, "status": 422}})


def model_argument_error(code: str, message: str) -> JSONResponse:
    """The 400 for an argument refused before the model's server saw it."""
    return MeteredUnnumbered(
        status_code=400,
        media_type="application/json; charset=utf-8",
        content={"error": {"code": code, "message": message, "details": message}},
        headers={"x-ms-error-code": code},
    )


def response_not_found(response_id: str) -> JSONResponse:
    return openai_error(
        404,
        f"Response with id '{response_id}' not found.",
    )


def conversation_not_found(conversation_id: str) -> JSONResponse:
    return openai_error(404, f"Conversation with id '{conversation_id}' not found.")


def injected_fault(fault: Any) -> JSONResponse:
    """The answer an operator-injected fault rule replaces the real one with.

    The envelope is the Azure resource one (``error.code`` / ``error.message``
    plus ``x-ms-error-code``). A ``rate_limit`` fault carries ``Retry-After``
    and ``retry-after-ms``. ``x-foundry-injected-fault`` names the fault type
    so a test can tell an injected failure from a real one.
    """
    headers = {"x-ms-error-code": fault.code, "x-foundry-injected-fault": fault.type}
    if fault.retry_after_seconds is not None:
        headers["Retry-After"] = str(fault.retry_after_seconds)
        headers["retry-after-ms"] = str(fault.retry_after_seconds * 1000)
    return JSONResponse(
        status_code=fault.status,
        content={"error": {"code": fault.code, "message": fault.message}},
        headers=headers,
    )


# --- A spent rate limit: the 429 once a deployment's tokens or requests per minute are used ---


def _limit_kind(admission: Any) -> str:
    return "token" if admission.exceeded == "tokens" else "request"


def _retry_headers(admission: Any) -> dict[str, str]:
    retry_after = admission.retry_after_seconds
    return {"Retry-After": str(retry_after), "retry-after-ms": str(retry_after * 1000), **admission.headers()}


def _embeddings_limit_headers(admission: Any) -> dict[str, str]:
    return {
        "Retry-After": str(admission.retry_after_seconds),
        "x-ratelimit-reset-tokens": str(admission.retry_after_seconds),
        **{k: v for k, v in admission.headers().items() if k == "x-ratelimit-limit-tokens"},
    }


def embeddings_rate_limit(admission: Any, model: str, api_version: str | None = None) -> JSONResponse:
    """What v1 embeddings returned on 15 December 2026, which also named the region and tier.

    The deployment endpoint named the operation another way, with the request's ``api_version`` (18 December 2026).
    """
    asked = "Creates an embedding vector representing the input text. under OpenAI Language Model Instance API"
    if api_version is not None:
        asked = f"Embeddings_Create under Azure OpenAI API version {api_version}"
    message = (
        f"Your requests to {model} for {model} have exceeded the call rate limit. This request was for "
        f"{asked}. Please retry after {admission.retry_after_seconds} seconds."
    )
    if api_version is not None:
        message += " To increase your default rate limit, visit: https://aka.ms/oai/quotaincrease."
    return Unnumbered(
        status_code=429,
        content={"error": {"code": "RateLimitReached", "message": message}},
        headers=_embeddings_limit_headers(admission),
    )


def model_inference_embeddings_rate_limit(admission: Any) -> JSONResponse:
    """What ``/models`` embeddings returned on 17 December 2026, which also named the tier."""
    message = (
        "Requests to the Creates an embedding vector representing the input text. Operation under Azure AI Model "
        f"Inference API version {MODEL_INFERENCE_API_VERSION} have exceeded call rate limit. "
        f"Please retry after {admission.retry_after_seconds} seconds."
    )
    return Unnumbered(
        status_code=429,
        content={"error": {"code": "429", "message": message}},
        headers=_embeddings_limit_headers(admission),
    )


def chat_rate_limit(admission: Any, model: str) -> JSONResponse:
    """What chat completions returned on every endpoint, and Responses on the account. It sent no x-ms-error-code."""
    return JSONResponse(
        status_code=429,
        content={
            "error": {
                "message": f"Your requests to {model} for {model} have exceeded {_limit_kind(admission)} rate limit.",
                "type": "too_many_requests",
                "param": None,
                "code": "rate_limit_exceeded",
            }
        },
        headers=_retry_headers(admission),
    )


def responses_rate_limit(admission: Any) -> JSONResponse:
    """What a project's Responses returned on 11 December 2026. It sent no x-ms-error-code."""
    return JSONResponse(
        status_code=429,
        content={
            "error": {
                "code": "rate_limit_exceeded",
                "message": (
                    "Model deployment rate limit exceeded. Your requests have exceeded "
                    f"{_limit_kind(admission)} rate limit. Please retry after {admission.retry_after_seconds} seconds."
                ),
                "type": "error",
                "additionalInfo": {"rate_limit_source": "rapi"},
            }
        },
        headers=_retry_headers(admission),
    )
