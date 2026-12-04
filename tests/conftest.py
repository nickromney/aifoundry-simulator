from __future__ import annotations

import functools
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import app
from app import engine
from app.content_safety import SafetyStats
from app.main import create_app
from app.semantic_cache import SemanticCache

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


# Generation guard: the engine, the semantic cache and the safety counters are
# steps of app.generation.generate. Any test whose request reaches one of them
# from app code with no ``generate`` call on the stack fails, so a route that
# builds its own answer is caught the first time a test calls it (and the
# route gate below makes sure a test does).

APP_DIR = str(Path(app.__file__).resolve().parent)
GENERATION_STEPS: tuple[tuple[Any, str], ...] = (
    (engine, "chat_completion_payload"),
    (engine, "responses_payload"),
    (SemanticCache, "begin"),
    (SemanticCache, "complete"),
    (SemanticCache, "lookup"),
    (SemanticCache, "store"),
    (SafetyStats, "record_prompt_check"),
    (SafetyStats, "record_output_check"),
)


def caller_outside_generate(own_file: str, depth: int = 2) -> str | None:
    """The app frame that reached a generation step with no ``generate`` above it, if any.

    Frames in ``own_file`` (the step's own module) and frames outside app/
    (tests, scripts) do not count as callers.
    """
    frame = sys._getframe(depth)
    caller = None
    while frame is not None:
        code = frame.f_code
        if code.co_name == "generate" and code.co_filename == str(Path(APP_DIR, "generation.py")):
            return None
        if caller is None and code.co_filename.startswith(APP_DIR) and code.co_filename != own_file:
            caller = f"{Path(code.co_filename).name}:{frame.f_lineno} {code.co_name}()"
        frame = frame.f_back
    return caller


def guarded_step(function: Any) -> Any:
    own_file = function.__code__.co_filename

    @functools.wraps(function)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        caller = caller_outside_generate(own_file)
        if caller is not None:
            raise AssertionError(f"{function.__qualname__} was called from {caller}, outside app.generation.generate")
        return function(*args, **kwargs)

    return guarded


@pytest.fixture(autouse=True)
def _generation_steps_run_inside_generate(monkeypatch):
    for owner, name in GENERATION_STEPS:
        monkeypatch.setattr(owner, name, guarded_step(getattr(owner, name)))


# Route ownership gate: every route the app serves must be answered without a
# client or server error by a test that carries a ``contract`` marker. A new
# wire surface therefore fails the full suite until it has a contract id
# (contracts/contract_matrix.yml) and an owning test. Checked only when every
# test file ran, nothing was deselected, and the run passed.

# Routes whose only possible answer is an error, with the reason.
ERROR_ONLY_ROUTES = {
    # Nothing the simulator stores is ever in progress, so cancel always refuses.
    ("POST", "/openai/v1/responses/{response_id}/cancel"),
}

_ROUTES_HIT: set[tuple[str, str]] = set()
_ROUTES_ANSWERED: set[tuple[str, str]] = set()
_DESELECTED: list[Any] = []
_COLLECTED_FILES: set[Path] = set()


@pytest.fixture(autouse=True)
def _record_routes_hit_by_contract_tests(request, monkeypatch):
    if request.node.get_closest_marker("contract") is None:
        yield
        return
    original = APIRoute.handle

    async def handle(self, scope, receive, send):
        key = (scope["method"], self.path)
        _ROUTES_HIT.add(key)

        async def recording_send(message):
            if message["type"] == "http.response.start" and message["status"] < 400:
                _ROUTES_ANSWERED.add(key)
            await send(message)

        await original(self, scope, receive, recording_send)

    monkeypatch.setattr(APIRoute, "handle", handle)
    yield


def _api_routes(routes) -> Iterator[APIRoute]:
    """Every APIRoute, including those FastAPI keeps inside an included router."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
            continue
        nested = getattr(getattr(route, "original_router", route), "routes", None)
        if nested:
            yield from _api_routes(nested)


METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def served_routes(application: FastAPI) -> set[tuple[str, str]]:
    """(method, path) for everything the app answers: the schema, plus routes hidden from it."""
    served = {
        (method.upper(), path)
        for path, operations in application.openapi()["paths"].items()
        for method in operations
        if method.upper() in METHODS
    }
    for route in _api_routes(application.routes):
        if not route.include_in_schema:
            served |= {(method, route.path) for method in route.methods or () if method in METHODS}
    return served


def unowned_routes(application: FastAPI | None = None) -> list[str]:
    served = served_routes(application or create_app(EXAMPLE_CONFIG))
    problems = [f"{method} {path} (never requested)" for method, path in served - _ROUTES_HIT]
    problems += [
        f"{method} {path} (only ever answered with an error)"
        for method, path in (served & _ROUTES_HIT) - _ROUTES_ANSWERED - ERROR_ONLY_ROUTES
    ]
    return sorted(problems)


def pytest_deselected(items):
    _DESELECTED.extend(items)


def pytest_collection_finish(session):
    _COLLECTED_FILES.update(Path(str(item.fspath)).resolve() for item in session.items)


def is_full_run(config, collected_files: set[Path], deselected: int) -> bool:
    """True when every test file took part and nothing was filtered out."""
    if config.getoption("collectonly") or deselected or hasattr(config, "workerinput"):
        return False
    if getattr(config.option, "numprocesses", None):
        return False  # pytest-xdist: the hits are recorded in the workers
    every_file = {path.resolve() for path in Path(__file__).parent.glob("test_*.py")}
    return every_file <= collected_files


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    if exitstatus != 0 or not is_full_run(config, _COLLECTED_FILES, len(_DESELECTED)):
        return
    unowned = unowned_routes()
    if unowned:
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_sep("=", "routes with no contract-marked test", red=True)
        for route in unowned:
            reporter.write_line(f"  {route}")
        reporter.write_line("Add a contract id to contracts/contract_matrix.yml and mark a test that calls the route.")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
