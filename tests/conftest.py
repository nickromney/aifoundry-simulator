from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Route

from app.main import create_app

API_KEY = "local-foundry-key-alpha"
SECOND_API_KEY = "local-foundry-key-beta"
ADMIN_KEY = "local-foundry-admin-key"
EXAMPLE_CONFIG = Path(__file__).resolve().parents[1] / "examples" / "foundry.json"

API_HEADERS = {"api-key": API_KEY, "content-type": "application/json"}
ADMIN_HEADERS = {"X-Foundry-Admin-Key": ADMIN_KEY}

CHAT_PATH = "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21"
EMBEDDINGS_PATH = "/openai/deployments/text-embedding-demo/embeddings?api-version=2024-10-21"
ANALYZE_PATH = "/contentsafety/text:analyze?api-version=2024-09-01"
SHIELD_PATH = "/contentsafety/text:shieldPrompt?api-version=2024-09-01"
CS_VERSION = "api-version=2024-09-01"


def base_config() -> dict[str, Any]:
    """Mirror of examples/foundry.json with zero latency for fast tests."""
    return {
        "name": "test-foundry",
        "auth": {
            "api_keys": [API_KEY, SECOND_API_KEY],
            "admin_keys": [ADMIN_KEY],
        },
        "semantic_cache": {
            "enabled": False,
            "score_threshold": 0.1,
            "ttl_seconds": 300,
            "max_entries": 512,
            "embeddings_deployment": "text-embedding-demo",
        },
        "deployments": [
            {
                "name": "gpt-demo",
                "model": "gpt-4o-mini",
                "kind": "chat",
                "latency_ms": 0,
                "content_filter": "default",
                "semantic_cache": {"enabled": True},
            },
            {
                "name": "gpt-nofilter",
                "model": "gpt-4o-mini",
                "kind": "chat",
                "content_filter": None,
                "semantic_cache": {"enabled": False},
            },
            {
                "name": "text-embedding-demo",
                "model": "text-embedding-3-small",
                "kind": "embeddings",
                "dimensions": 256,
                "content_filter": None,
            },
        ],
        "content_filters": [
            {
                "name": "default",
                "categories": {
                    "hate": "medium",
                    "self_harm": "medium",
                    "sexual": "medium",
                    "violence": "medium",
                },
                "prompt_shield": True,
                "blocklists": ["demo-blocklist"],
                "output_filter": True,
            }
        ],
        "blocklists": [
            {
                "name": "demo-blocklist",
                "description": "Demo terms blocked before reaching the model",
                "items": [
                    {"text": "contoso-secret-project"},
                    {"text": "internal-codename-\\w+", "is_regex": True},
                ],
            }
        ],
        "content_safety": {"simulation_triggers": True},
    }


@pytest.fixture
def make_client(tmp_path):
    def _make(config: dict[str, Any] | None = None) -> TestClient:
        document = config if config is not None else base_config()
        config_path = tmp_path / "foundry.json"
        config_path.write_text(json.dumps(document), encoding="utf-8")
        return TestClient(create_app(config_path))

    return _make


@pytest.fixture
def client(make_client) -> TestClient:
    return make_client()


def chat_body(prompt: str, **extra: Any) -> dict[str, Any]:
    return {"messages": [{"role": "user", "content": prompt}], **extra}


# Route ownership gate: every route the app serves must be exercised by a test
# that carries a ``contract`` marker. A new wire surface therefore fails the
# full suite until it has a contract id (contracts/contract_matrix.yml) and an
# owning test. Checked only on a full, passing run.

_ROUTES_HIT: set[tuple[str, str]] = set()


@pytest.fixture(autouse=True)
def _record_routes_hit_by_contract_tests(request, monkeypatch):
    if request.node.get_closest_marker("contract") is None:
        yield
        return
    original = Route.handle

    async def handle(self, scope, receive, send):
        _ROUTES_HIT.add((scope["method"], self.path))
        await original(self, scope, receive, send)

    monkeypatch.setattr(Route, "handle", handle)
    yield


def unowned_routes() -> list[str]:
    served = {
        (method, route.path)
        for route in create_app(EXAMPLE_CONFIG).routes
        if isinstance(route, APIRoute)  # the app's own routes, not FastAPI's /openapi.json
        for method in route.methods or ()
        if method not in ("HEAD", "OPTIONS")
    }
    return sorted(f"{method} {path}" for method, path in served - _ROUTES_HIT)


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    full_run = (
        config.args_source == config.ArgsSource.TESTPATHS
        and not config.getoption("keyword")
        and not config.getoption("markexpr")
        and not config.getoption("collectonly")
    )
    if not full_run or exitstatus != 0:
        return
    unowned = unowned_routes()
    if unowned:
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_sep("=", "routes with no contract-marked test", red=True)
        for route in unowned:
            reporter.write_line(f"  {route}")
        reporter.write_line("Add a contract id to contracts/contract_matrix.yml and mark a test that calls the route.")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
