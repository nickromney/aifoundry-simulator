from __future__ import annotations

import functools
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, settings
from starlette.applications import Starlette
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

import app
from app import engine
from app.content_safety import SafetyStats
from app.main import create_app, openapi_document, serve_openapi
from app.semantic_cache import SemanticCache

API_KEY = "local-foundry-key-alpha"
SECOND_API_KEY = "local-foundry-key-beta"
ADMIN_KEY = "local-foundry-admin-key"
REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = REPO_ROOT / "examples" / "foundry.json"

API_HEADERS = {"api-key": API_KEY, "content-type": "application/json"}
ADMIN_HEADERS = {"X-Foundry-Admin-Key": ADMIN_KEY}

CHAT_PATH = "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21"
EMBEDDINGS_PATH = "/openai/deployments/text-embedding-demo/embeddings?api-version=2024-10-21"
ANALYZE_PATH = "/contentsafety/text:analyze?api-version=2024-09-01"
SHIELD_PATH = "/contentsafety/text:shieldPrompt?api-version=2024-09-01"
CS_VERSION = "api-version=2024-09-01"


# The gate runs the same random cases every time, so it never fails on a change that is not at fault.
# ``make fuzz`` draws new ones, and more of them, and remembers in .hypothesis/ any that failed.
_SLOW = [HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much]
settings.register_profile(
    "gate", derandomize=True, database=None, deadline=None, max_examples=150, suppress_health_check=_SLOW
)
settings.register_profile("long", deadline=None, max_examples=5_000, suppress_health_check=_SLOW)
settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "gate"))


def base_config() -> dict[str, Any]:
    """Mirror of examples/foundry.json with zero latency for fast tests, and no rate limits: a test sets its own."""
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


def reasoning_config() -> dict[str, Any]:
    """``base_config`` with gpt-demo serving the reasoning model the live replies were recorded from."""
    config = base_config()
    config["deployments"][0]["model"] = "gpt-6.1-terra"
    return config


@pytest.fixture
def make_client(tmp_path):
    def _make(config: dict[str, Any] | None = None) -> TestClient:
        document = config if config is not None else base_config()
        config_path = tmp_path / "foundry.json"
        config_path.write_text(json.dumps(document), encoding="utf-8")
        return TestClient(create_app(config_path))

    return _make


@pytest.fixture(scope="session")
def shared_client(tmp_path_factory) -> TestClient:
    """One client for a run of random requests. A 500 is returned, not raised; a test that changes state resets it."""
    path = tmp_path_factory.mktemp("shared") / "foundry.json"
    path.write_text(json.dumps(base_config()), encoding="utf-8")
    return TestClient(create_app(path), raise_server_exceptions=False)


@pytest.fixture
def client(make_client) -> TestClient:
    return make_client()


def chat_body(prompt: str, **extra: Any) -> dict[str, Any]:
    return {"messages": [{"role": "user", "content": prompt}], **extra}


def chat(client, prompt="hello", path=CHAT_PATH, **extra):
    return client.post(path, headers=API_HEADERS, json=chat_body(prompt, **extra))


def sse_data_events(response) -> list[dict]:
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]


# Generation guard: the engine, the semantic cache and the safety counters are
# steps of app.generation.generate. Any test whose request reaches one of them
# from app code with no ``generate`` call on the stack fails, so a route that
# builds its own answer is caught the first time a test calls it (and the
# route gate below makes sure a test does). The check reads the call stack, so
# it does not see a step run on another thread; nothing in the app does that.

APP_DIR = str(Path(app.__file__).resolve().parent)
GENERATION_STEPS: tuple[tuple[Any, str], ...] = (
    (engine, "chat_completion_payload"),
    (engine, "responses_payload"),
    (engine, "completion_result"),
    (engine, "completion_text"),
    (SemanticCache, "begin"),
    (SemanticCache, "complete"),
    (SemanticCache, "lookup"),
    (SemanticCache, "store"),
    (SafetyStats, "record_prompt_check"),
    (SafetyStats, "record_output_check"),
)


def _is_generate(name: str) -> bool:
    """``generate``, or the name mutmut gives its original and mutated copies under mutation testing."""
    return name == "generate" or name.startswith("x_generate__mutmut_")


def caller_outside_generate(own_file: str, depth: int = 2) -> str | None:
    """The app frame that reached a generation step with no ``generate`` above it, if any.

    Frames in ``own_file`` (the step's own module) and frames outside app/
    (tests, scripts) do not count as callers.
    """
    frame = sys._getframe(depth)
    caller = None
    while frame is not None:
        code = frame.f_code
        if _is_generate(code.co_name) and code.co_filename == str(Path(APP_DIR, "generation.py")):
            return None
        if caller is None and code.co_filename.startswith(APP_DIR) and code.co_filename != own_file:
            caller = f"{Path(code.co_filename).name}:{frame.f_lineno} {code.co_name}()"
        frame = frame.f_back
    return caller


def guarded_step(function: Any, violations: list[str]) -> Any:
    # The module's file, not the code object's: mutmut wraps every function in a trampoline of its own.
    own_file = str(sys.modules[function.__module__].__file__)

    @functools.wraps(function)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        caller = caller_outside_generate(own_file)
        if caller is not None:
            violations.append(f"{function.__qualname__} was called from {caller}, outside app.generation.generate")
            raise AssertionError(violations[-1])
        return function(*args, **kwargs)

    return guarded


@pytest.fixture(autouse=True)
def _generation_steps_run_inside_generate(monkeypatch):
    violations: list[str] = []
    for owner, name in GENERATION_STEPS:
        monkeypatch.setattr(owner, name, guarded_step(getattr(owner, name), violations))
    yield violations
    # Checked again here in case app code caught the AssertionError above.
    assert not violations, violations


# Route ownership gate: every route the app serves must get a
# non-error answer in some test that carries a ``contract`` marker. A new wire
# surface therefore fails the full suite until a contract test exercises it.
# The gate does not check which contract id that test carries, or what it
# asserts: tests/test_contract_matrix.py ties ids to tests, and review ties
# the test to the route. Mounted apps (the console's static files), websockets
# and the schema route /openapi.json are outside it; /openapi.json has its own
# contract (FDY-OPENAPI). Checked only when
# every test file was collected, nothing was deselected, and the run passed.

# Routes whose only possible answer is an error, with the reason.
ERROR_ONLY_ROUTES = {
    # Nothing the simulator stores is ever in progress, so cancel always refuses.
    ("POST", "/openai/v1/responses/{response_id}/cancel"),
}
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}

_ROUTES_HIT: set[tuple[str, str]] = set()
_ROUTES_ANSWERED: set[tuple[str, str]] = set()
_DESELECTED: list[Any] = []
_COLLECTED_FILES: set[Path] = set()


def _template(path: str) -> str:
    """A route path as the schema writes it: ``{name:converter}`` becomes ``{name}``."""
    return re.sub(r"\{(\w+):\w+\}", r"{\1}", path)


def requested_template(route: Route, request_path: str) -> str:
    """The full template a request matched: the mount prefix it arrived under, then the route's own path.

    A route inside ``Mount(prefix, routes=...)`` only knows its own path, so
    the prefix is whatever precedes the part of the URL the route matched.
    """
    starts = [0] + [index for index, character in enumerate(request_path) if character == "/"]
    prefix = next((request_path[:start] for start in starts if route.path_regex.match(request_path[start:])), "")
    return prefix + _template(route.path)


def record_route_hits(monkeypatch) -> None:
    """Until ``monkeypatch`` is undone, note each route a request reaches and whether it answered without an error."""
    original = Route.handle

    async def handle(self, scope, receive, send):
        key = (scope["method"], requested_template(self, scope["path"]))
        _ROUTES_HIT.add(key)

        async def recording_send(message):
            if message["type"] == "http.response.start" and message["status"] < 400:
                _ROUTES_ANSWERED.add(key)
            await send(message)

        await original(self, scope, receive, recording_send)

    monkeypatch.setattr(Route, "handle", handle)


@pytest.fixture(autouse=True)
def _record_routes_hit_by_contract_tests(request, monkeypatch):
    if request.node.get_closest_marker("contract") is not None:
        record_route_hits(monkeypatch)


def _api_routes(routes, prefix: str = "") -> Iterator[tuple[Route, str]]:
    """Every Route but the schema route, with its full path template, including those inside mounts."""
    for route in routes:
        if isinstance(route, Route):
            if route.endpoint is not serve_openapi:
                yield route, prefix + _template(route.path)
        elif isinstance(route, Mount):
            yield from _api_routes(route.routes, prefix + route.path)


def served_routes(application: Starlette) -> set[tuple[str, str]]:
    """(method, path template) for every route: the schema, plus routes hidden from it."""
    served = {
        (method.upper(), path)
        for path, operations in openapi_document(application)["paths"].items()
        for method in operations
        if method.upper() in METHODS
    }
    for route, template in _api_routes(application.routes):
        served |= {(method, template) for method in route.methods or () if method in METHODS}
    return served


def unowned_routes(application: Starlette | None = None) -> list[str]:
    served = served_routes(application or create_app(EXAMPLE_CONFIG))
    problems = [f"{method} {path} (never requested)" for method, path in served - _ROUTES_HIT]
    problems += [
        f"{method} {path} (only ever answered with an error)"
        for method, path in (served & _ROUTES_HIT) - _ROUTES_ANSWERED - ERROR_ONLY_ROUTES
    ]
    return sorted(problems)


def pytest_deselected(items):
    _DESELECTED.extend(items)


def pytest_collectreport(report):
    # Every test module pytest collected, including one whose tests were all
    # skipped at import, which contributes no items.
    if report.nodeid.endswith(".py"):
        _COLLECTED_FILES.add((REPO_ROOT / report.nodeid).resolve())


def is_full_run(config, collected_files: set[Path], deselected: int) -> bool:
    """True when every test file was collected and nothing was filtered out."""
    if config.getoption("collectonly") or deselected or hasattr(config, "workerinput"):
        return False
    if getattr(config.option, "numprocesses", None):
        return False  # pytest-xdist: the hits are recorded in the workers
    if any("::" in str(argument) for argument in config.args):
        return False  # a test picked out by node id
    every_file = {path.resolve() for path in Path(__file__).parent.glob("test_*.py")}
    return every_file <= collected_files


def pytest_sessionfinish(session, exitstatus):
    config = session.config
    if exitstatus != 0 or not is_full_run(config, _COLLECTED_FILES, len(_DESELECTED)):
        return
    unowned = unowned_routes()
    if unowned:
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        reporter.write_sep("=", "FAILED: routes no contract-marked test exercises", red=True)
        for route in unowned:
            reporter.write_line(f"  {route}")
        reporter.write_line(
            "Give the surface a contract id in contracts/contract_matrix.yml and mark a test that gets a "
            "non-error answer from the route."
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
