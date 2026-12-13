"""Application factory.

``create_app`` loads the config eagerly so an invalid config fails container
start rather than the first request. The module-level ``app`` is the uvicorn
entrypoint (``app.main:app``); tests build isolated instances with explicit
config paths.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app import SERVICE_NAME, SERVICE_VERSION, errors
from app.config import load_config
from app.routes import content_safety_api, inference, language_api, management
from app.state import AppState

CONSOLE_DIR = Path(__file__).resolve().parent / "console"
_PROJECT_V1 = re.compile(r"^/api/projects/[^/]+(/openai/v1(?:/.*)?)$")


class ProjectEndpointAlias:
    """Serve the v1 API at the Foundry project endpoint too.

    Azure's SDKs are given ``.../api/projects/<project>`` and call
    ``/openai/v1/...`` under it. Projects are not modelled, so any project
    name reaches the one resource: the prefix is dropped before routing.
    That the request came in under a project is kept in the request state
    (``errors.PROJECT_ROUTE``), because a project answered some errors in its
    own shape (app/errors.py).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            match = _PROJECT_V1.match(scope["path"])
            if match is not None:
                scope = {
                    **scope,
                    "path": match.group(1),
                    "raw_path": match.group(1).encode("ascii", "ignore"),
                    "state": {**scope.get("state", {}), errors.PROJECT_ROUTE: True},
                }
        await self.app(scope, receive, send)


class _ConsoleFiles(StaticFiles):
    """The console's files, rechecked on every load so an upgraded simulator is not shown with an old page.

    Without Cache-Control a browser guesses how long to keep them; the ETag makes the recheck a 304.
    """

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


def create_app(config_path: str | Path | None = None) -> FastAPI:
    config = load_config(config_path)
    application = FastAPI(title="Azure AI Foundry Simulator", version=SERVICE_VERSION, docs_url=None, redoc_url=None)
    application.state.foundry = AppState(config=config)

    def reset() -> AppState:
        """Replace the runtime state with a fresh one built from the config file.

        The config is loaded before anything is replaced, so a file that has
        become invalid raises ``ConfigError`` and leaves the running state
        alone. The JWKS cache and the start time are carried over: fetched
        signing keys are not simulator state, and uptime is the process's.
        """
        previous: AppState = application.state.foundry
        fresh = AppState(config=load_config(config_path), jwks=previous.jwks, started_at=previous.started_at)
        application.state.foundry = fresh
        return fresh

    application.state.reset = reset
    application.add_middleware(ProjectEndpointAlias)

    application.include_router(inference.azure_router)
    application.include_router(inference.v1_router)
    application.include_router(inference.models_router)
    application.include_router(content_safety_api.router)
    application.include_router(language_api.router)
    application.include_router(management.router)
    # The operator console: static files, no build step, same origin as the
    # management API it reads. It holds no secret; the page asks for the admin key.
    application.mount("/foundry/console", _ConsoleFiles(directory=CONSOLE_DIR, html=True), name="console")

    @application.get("/")
    async def root_hint() -> dict[str, object]:
        return {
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
                "model_inference_chat": "/models/chat/completions?api-version=2025-04-01",
                "model_inference_embeddings": "/models/embeddings?api-version=2025-04-01",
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

    return application


app = create_app()
