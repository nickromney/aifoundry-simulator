"""Application factory.

``create_app`` loads the config eagerly so an invalid config fails container
start rather than the first request. The module-level ``app`` is the uvicorn
entrypoint (``app.main:app``); tests build isolated instances with explicit
config paths.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI

from app import SERVICE_NAME, SERVICE_VERSION
from app.config import load_config
from app.routes import content_safety_api, inference, language_api, management
from app.state import AppState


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

    application.include_router(inference.azure_router)
    application.include_router(inference.v1_router)
    application.include_router(inference.models_router)
    application.include_router(content_safety_api.router)
    application.include_router(language_api.router)
    application.include_router(management.router)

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
                "model_inference_chat": "/models/chat/completions?api-version=2025-04-01",
                "model_inference_embeddings": "/models/embeddings?api-version=2025-04-01",
                "content_safety_analyze": "/contentsafety/text:analyze?api-version=2024-09-01",
                "content_safety_shield_prompt": "/contentsafety/text:shieldPrompt?api-version=2024-09-01",
                "content_safety_blocklists": "/contentsafety/text/blocklists?api-version=2024-09-01",
                "language_pii": "/language/:analyze-text?api-version=2026-05-01",
                "health": "/foundry/health",
                "management_status": "/foundry/management/status",
                "management_faults": "/foundry/management/faults",
                "management_reset": "/foundry/management/reset",
            },
        }

    return application


app = create_app()
