"""The route ownership gate in conftest.py reports what it is meant to.

The gate runs after the session, so a mistake in it fails silently: it would
simply report nothing. These tests plant routes and run shapes and check the
gate notices.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from tests import conftest


def _app_with_planted_routes() -> FastAPI:
    application = FastAPI()
    router = APIRouter(prefix="/planted")

    @router.get("/in-router")
    def in_router() -> dict:
        return {}

    @router.put("/hidden", include_in_schema=False)
    def hidden() -> dict:
        return {}

    @application.post("/top-level")
    def top_level() -> dict:
        return {}

    application.include_router(router)
    return application


def test_routes_declared_on_a_router_are_served_routes():
    served = conftest.served_routes(_app_with_planted_routes())
    assert served == {("GET", "/planted/in-router"), ("PUT", "/planted/hidden"), ("POST", "/top-level")}


def test_the_real_app_serves_more_than_its_top_level_route():
    served = conftest.served_routes(conftest.create_app(conftest.EXAMPLE_CONFIG))
    assert ("POST", "/openai/deployments/{deployment_name}/chat/completions") in served
    assert ("PUT", "/foundry/management/deployments/{name}") in served
    assert len(served) >= 44


def test_an_unrequested_router_route_is_reported():
    unowned = conftest.unowned_routes(_app_with_planted_routes())
    assert "GET /planted/in-router (never requested)" in unowned
    assert "PUT /planted/hidden (never requested)" in unowned


def test_a_route_only_answered_with_errors_is_reported(monkeypatch):
    key = ("GET", "/planted/in-router")
    monkeypatch.setattr(conftest, "_ROUTES_HIT", conftest._ROUTES_HIT | {key})
    monkeypatch.setattr(conftest, "_ROUTES_ANSWERED", conftest._ROUTES_ANSWERED - {key})
    assert "GET /planted/in-router (only ever answered with an error)" in conftest.unowned_routes(
        _app_with_planted_routes()
    )
    monkeypatch.setattr(conftest, "_ROUTES_ANSWERED", conftest._ROUTES_ANSWERED | {key})
    assert not [line for line in conftest.unowned_routes(_app_with_planted_routes()) if "in-router" in line]


def test_a_prefixed_include_and_a_path_converter_can_be_owned(monkeypatch):
    """The served template and the requested template agree for both shapes."""
    application = FastAPI()
    outer, inner = APIRouter(prefix="/own"), APIRouter()

    @outer.get("/files/{name:path}", include_in_schema=False)
    def files(name: str) -> dict:
        return {}

    @inner.get("/deep/{item_id}")
    def deep(item_id: str) -> dict:
        return {}

    outer.include_router(inner, prefix="/in")
    application.include_router(outer, prefix="/api")
    expected = {("GET", "/api/own/files/{name}"), ("GET", "/api/own/in/deep/{item_id}")}
    assert conftest.served_routes(application) == expected

    monkeypatch.setattr(conftest, "_ROUTES_HIT", set())
    monkeypatch.setattr(conftest, "_ROUTES_ANSWERED", set())
    assert len(conftest.unowned_routes(application)) == 2
    conftest.record_route_hits(monkeypatch)
    client = TestClient(application)
    assert client.get("/api/own/files/a/b.txt").status_code == 200
    assert client.get("/api/own/in/deep/7").status_code == 200
    assert conftest._ROUTES_ANSWERED == expected
    assert conftest.unowned_routes(application) == []


def _config(args=("tests",), **options) -> SimpleNamespace:
    defaults = {"collectonly": False, "numprocesses": None}
    return SimpleNamespace(
        getoption=lambda name: {**defaults, **options}[name], option=SimpleNamespace(**options), args=list(args)
    )


def test_full_run_means_every_test_file_and_nothing_deselected():
    every_file = {path.resolve() for path in Path(__file__).parent.glob("test_*.py")}
    assert conftest.is_full_run(_config(), every_file, 0)
    assert not conftest.is_full_run(_config(), every_file - {Path(__file__).resolve()}, 0), "a file was left out"
    assert not conftest.is_full_run(_config(), every_file, 1), "-k, -m, --deselect and --lf deselect items"
    assert not conftest.is_full_run(_config(collectonly=True), every_file, 0)
    assert not conftest.is_full_run(_config(numprocesses=2), every_file, 0)
    assert not conftest.is_full_run(_config(args=["tests/test_chat.py::test_x", "tests"]), every_file, 0)


def test_a_module_counts_as_collected_even_with_no_tests(monkeypatch):
    """A module skipped at import yields a collect report and no items; it must not switch the gate off."""
    monkeypatch.setattr(conftest, "_COLLECTED_FILES", set())
    for nodeid in ("tests/test_skipped_at_import.py", "tests", "", "tests/test_chat.py::TestClass"):
        conftest.pytest_collectreport(SimpleNamespace(nodeid=nodeid))
    assert conftest._COLLECTED_FILES == {(conftest.REPO_ROOT / "tests/test_skipped_at_import.py").resolve()}
