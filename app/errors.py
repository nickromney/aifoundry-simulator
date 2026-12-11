"""Azure-shaped error payload helpers.

Each helper mirrors the wire shape the corresponding real Azure surface
returns so client code and gateway policies exercised against the simulator
handle the same failure bodies they would see in Azure.
"""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse


def openai_error(
    status_code: int,
    message: str,
    *,
    code: str | None = None,
    error_type: str | None = "invalid_request_error",
    param: str | None = None,
) -> JSONResponse:
    """OpenAI-style error envelope used by chat/embeddings/responses surfaces."""
    body: dict[str, Any] = {"error": {"message": message, "type": error_type, "param": param, "code": code}}
    return JSONResponse(status_code=status_code, content=body)


def azure_resource_error(status_code: int, code: str, message: str) -> JSONResponse:
    """Azure resource-style error envelope (auth failures, missing api-version)."""
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
        headers={"x-ms-error-code": code},
    )


def missing_api_version() -> JSONResponse:
    return azure_resource_error(
        400,
        "MissingApiVersionParameter",
        "The api-version query parameter (?api-version=) is required for all requests.",
    )


def deployment_not_found(deployment: str) -> JSONResponse:
    return azure_resource_error(
        404,
        "DeploymentNotFound",
        f"The API deployment for this resource does not exist. Deployment '{deployment}' is not "
        "configured in the simulator config. Check /foundry/management/deployments for the loaded set.",
    )


def unauthorized() -> JSONResponse:
    return azure_resource_error(
        401,
        "401",
        "Access denied due to invalid subscription key or wrong API endpoint. Make sure to provide a "
        "valid key in the 'api-key' header (or 'Authorization: Bearer') for an active deployment.",
    )


def responses_content_filter_error() -> JSONResponse:
    """The 400 the Responses API documents for a blocked prompt: code and message only.

    The verdict is not in the body; Azure's v1 error has no ``innererror``
    (https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses).
    """
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "code": "content_filter",
                "message": "The response was filtered due to the prompt triggering content management policy.",
            }
        },
        headers={"x-ms-error-code": "content_filter"},
    )


def auth_failure(failure: Any) -> JSONResponse:
    """Azure OpenAI 401 for a rejected credential, keeping key/token/role distinct."""
    if failure.kind == "key":
        return unauthorized()
    return azure_resource_error(401, failure.code, failure.message)


def content_filter_error(content_filter_result: dict[str, Any], *, model_inference: bool = False) -> JSONResponse:
    """The documented Azure OpenAI 400 returned when the prompt trips the content filter."""
    if model_inference:
        return JSONResponse(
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
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "message": (
                    "The response was filtered due to the prompt triggering Azure OpenAI's content "
                    "management policy. Please modify your prompt and retry. To learn more about our "
                    "content filtering policies please read our documentation."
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
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
        headers={"x-ms-error-code": code},
    )


def language_error(status_code: int, code: str, message: str, *, inner_code: str | None = None) -> JSONResponse:
    """Azure AI Language error envelope (``error`` with optional ``innererror``)."""
    error: dict[str, Any] = {"code": code, "message": message}
    if inner_code is not None:
        error["innererror"] = {"code": inner_code, "message": message}
    return JSONResponse(status_code=status_code, content={"error": error}, headers={"x-ms-error-code": code})


def model_inference_error(
    status_code: int,
    code: str,
    message: str,
    *,
    location: list[str] | None = None,
    input_value: Any = None,
) -> JSONResponse:
    """Azure AI Model Inference validation envelope.

    The ``/models`` family does not use the OpenAI ``{"error": ...}``
    envelope for parameter validation.  Its documented 422 response puts the
    location and offending value in ``detail`` alongside ``status``/``code``.
    """
    detail: dict[str, Any] = {}
    if location is not None:
        detail["loc"] = ["body", *location]
    if input_value is not None:
        detail["input"] = input_value
    return JSONResponse(
        status_code=status_code,
        content={"status": status_code, "code": code, "detail": detail, "message": message},
        headers={"x-ms-error-code": code},
    )


def response_not_found(response_id: str) -> JSONResponse:
    return openai_error(
        404,
        f"No response found with id '{response_id}'.",
        code="response_not_found",
        error_type="invalid_request_error",
    )


def conversation_not_found(conversation_id: str) -> JSONResponse:
    return openai_error(
        404,
        f"Conversation with id '{conversation_id}' not found.",
        code="conversation_not_found",
        error_type="invalid_request_error",
    )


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


def rate_limit_exceeded(admission: Any) -> JSONResponse:
    """The 429 a deployment answers once its tokens-per-minute or requests-per-minute limit is spent."""
    kind = "token" if admission.exceeded == "tokens" else "request"
    retry_after = admission.retry_after_seconds
    return JSONResponse(
        status_code=429,
        content={
            "error": {
                "code": "429",
                "message": (
                    f"Requests to this deployment have exceeded the {kind} rate limit of its configured quota. "
                    f"Please retry after {retry_after} seconds."
                ),
            }
        },
        headers={
            "x-ms-error-code": "429",
            "Retry-After": str(retry_after),
            "retry-after-ms": str(retry_after * 1000),
            **admission.headers(),
        },
    )
