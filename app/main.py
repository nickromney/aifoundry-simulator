"""Application factory.

``create_app`` loads the config eagerly so an invalid config fails container
start rather than the first request. The module-level ``app`` is the uvicorn
entrypoint (``app.main:app``); tests build isolated instances with explicit
config paths.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import SERVICE_NAME, SERVICE_VERSION, errors, wire
from app.config import load_config
from app.refusals import Refusal, v1_endpoint
from app.routes import content_safety_api, inference, language_api, management
from app.routing import RouteTable
from app.state import AppState

CONSOLE_DIR = Path(__file__).resolve().parent / "console"
_PROJECT_V1 = re.compile(r"^/api/projects/([^/]+)(/openai/v1(?:/.*)?)$")


def _is_own(path: str) -> bool:
    """Whether a path is the simulator's own page or ``/foundry`` route, which Azure does not have."""
    return path in ("/", "/openapi.json", "/foundry") or path.startswith("/foundry/")


class ServiceRequestId:
    """Give every data-plane reply an ``apim-request-id``, as every recorded one had, refusals and 404s included."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _is_own(scope["path"]):
            await self.app(scope, receive, send)
            return

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)[wire.SERVICE_REQUEST_ID] = str(uuid.uuid4())
            await send(message)

        await self.app(scope, receive, send_with_id)


class ProjectEndpointAlias:
    """Serve the v1 API at the Foundry project endpoint too.

    Azure's SDKs are given ``.../api/projects/<project>`` and call
    ``/openai/v1/...`` under it. Projects are not modelled, so any project
    name reaches the one resource: the prefix is dropped before routing.
    The project's name is kept in the request state
    (``errors.PROJECT_ROUTE``), because a project answered some errors in its
    own shape (app/refusals.py).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            match = _PROJECT_V1.match(scope["path"])
            if match is not None:
                if match.group(2).endswith("/"):
                    # The router answers a trailing slash with a redirect, written from the path it is given.
                    send = _within_project(send, quote(f"/api/projects/{match.group(1)}").encode("ascii"))
                scope = {
                    **scope,
                    "path": match.group(2),
                    "raw_path": match.group(2).encode("ascii", "ignore"),
                    "state": {**scope.get("state", {}), errors.PROJECT_ROUTE: match.group(1)},
                }
        await self.app(scope, receive, send)


def _within_project(send: Send, prefix: bytes) -> Send:
    """``send``, with the project's prefix put back on the path a redirect names."""

    async def send_redirect(message: Message) -> None:
        if message["type"] == "http.response.start" and message["status"] == 307:
            headers = []
            for name, value in message.get("headers", ()):
                if name == b"location":
                    origin, slash, path = value.partition(b"/openai/v1")
                    value = origin + prefix + slash + path
                headers.append((name, value))
            message = {**message, "headers": headers}
        await send(message)

    return send_redirect


class _ConsoleFiles(StaticFiles):
    """The console's files, rechecked on every load so an upgraded simulator is not shown with an old page.

    Without Cache-Control a browser guesses how long to keep them; the ETag makes the recheck a 304.
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


OPENAPI_INFO = {"title": "Azure AI Foundry Simulator", "version": SERVICE_VERSION}


def openapi_document(application: Starlette) -> dict[str, Any]:
    """The route list served at /openapi.json: every route's path, methods and path parameters.

    It is read from the app's route table, so it lists what is served and nothing else.
    Bodies and answers are not described: the handlers check requests themselves.
    """
    paths: dict[str, dict[str, Any]] = {}
    for route in application.routes:
        if not isinstance(route, Route) or not route.include_in_schema:
            continue
        operation: dict[str, Any] = {}
        if route.param_convertors:
            operation["parameters"] = [
                {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
                for name in route.param_convertors
            ]
        operation["responses"] = {
            "200": {"description": "Successful Response", "content": {"application/json": {"schema": {}}}}
        }
        for method in sorted(route.methods or ()):
            paths.setdefault(route.path_format, {})[method.lower()] = operation
    return {"openapi": "3.1.0", "info": dict(OPENAPI_INFO), "paths": paths}


async def serve_openapi(request: Request) -> Response:
    return JSONResponse(openapi_document(request.app))


async def _http_error(request: Request, exc: Exception) -> Response:
    """No route for the URL or for the method.

    Azure answered both with a 404 on 15 December 2026: an account with
    ``Resource not found``, a project with no body. The simulator's own pages
    and ``/foundry`` keep the router's 404, and its 405 with ``Allow``.
    """
    assert isinstance(exc, HTTPException)
    path = request.url.path
    if exc.status_code in (404, 405) and not _is_own(path):
        if path.startswith("/api/projects/") or errors.from_project(request):
            return wire.name_service(errors.project_path_not_found(), numbered=False)
        return errors.resource_not_found()
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


async def _refused(request: Request, exc: Exception) -> Response:
    """A refusal from an inference route that serves no operation: stored responses, conversations and models."""
    assert isinstance(exc, Refusal)
    return wire.name_service(exc.reply(v1_endpoint(request)))


def create_app(config_path: str | Path | None = None) -> Starlette:
    config = load_config(config_path)
    application = Starlette(routes=[Route("/openapi.json", serve_openapi, include_in_schema=False, name="openapi")])
    application.add_exception_handler(HTTPException, _http_error)
    application.add_exception_handler(Refusal, _refused)
    application.state.foundry = AppState(config=config)

    def reset() -> AppState:
        """Replace the runtime state with a fresh one built from the config file.

        The config is loaded before anything is replaced, so a file that has
        become invalid raises ``ConfigError`` and leaves the running state
        alone. The JWKS cache and the start time are carried over: fetched
        signing keys are not simulator state, and uptime is the process's.
        A key read from a ``public_key_file`` is read again.
        """
        previous: AppState = application.state.foundry
        fresh = AppState(config=load_config(config_path), jwks=previous.jwks, started_at=previous.started_at)
        previous.jwks.forget_key_files()
        application.state.foundry = fresh
        return fresh

    application.state.reset = reset
    application.add_middleware(ProjectEndpointAlias)
    application.add_middleware(ServiceRequestId)

    # Matched in this order: the first route whose path and method fit answers.
    for table in (
        inference.azure_router,
        inference.v1_router,
        inference.models_router,
        content_safety_api.router,
        language_api.router,
        management.router,
    ):
        application.router.routes.extend(table.routes)
    # The operator console: static files, no build step, same origin as the
    # management API it reads. It holds no secret; the page asks for the admin key.
    application.mount("/foundry/console", _ConsoleFiles(directory=CONSOLE_DIR, html=True), name="console")

    top = RouteTable()

    @top.get("/")
    async def root_hint(request: Request) -> Response:
        return JSONResponse(
            {
                "service": SERVICE_NAME,
                "version": SERVICE_VERSION,
                "resource": application.state.foundry.config.name,
                "entrypoints": {
                    "azure_openai_chat": "/openai/deployments/{deployment}/chat/completions?api-version=2024-10-21",
                    "azure_openai_embeddings": "/openai/deployments/{deployment}/embeddings?api-version=2024-10-21",
                    "foundry_v1_chat": "/openai/v1/chat/completions",
                    "foundry_v1_embeddings": "/openai/v1/embeddings",
                    "foundry_v1_responses": "/openai/v1/responses",
                    "foundry_v1_response_retrieve": "/openai/v1/responses/{id}",
                    "foundry_v1_response_input_items": "/openai/v1/responses/{id}/input_items",
                    "foundry_v1_response_delete": "/openai/v1/responses/{id}",
                    "foundry_v1_models": "/openai/v1/models",
                    "foundry_project_v1": "/api/projects/{project}/openai/v1/...",
                    "content_safety_protected_material": (
                        "/contentsafety/text:detectProtectedMaterial?api-version=2024-09-01"
                    ),
                    "model_inference_chat": "/models/chat/completions?api-version=2024-05-01-preview",
                    "model_inference_embeddings": "/models/embeddings?api-version=2024-05-01-preview",
                    "content_safety_analyze": "/contentsafety/text:analyze?api-version=2024-09-01",
                    "content_safety_shield_prompt": "/contentsafety/text:shieldPrompt?api-version=2024-09-01",
                    "content_safety_blocklists": "/contentsafety/text/blocklists?api-version=2024-09-01",
                    "language_pii": "/language/:analyze-text?api-version=2026-05-01",
                    "health": "/foundry/health",
                    "console": "/foundry/console/",
                    "management_status": "/foundry/management/status",
                    "management_requests": "/foundry/management/requests",
                    "management_faults": "/foundry/management/faults",
                    "management_reset": "/foundry/management/reset",
                },
            }
        )

    application.router.routes.extend(top.routes)
    return application


app = create_app()
