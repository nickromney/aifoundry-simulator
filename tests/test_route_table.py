"""What a route table does for every route it holds: the gate, a raised refusal, the finish.

The Content Safety and Language routes rely on these three. Their handlers no
longer check the caller themselves, so the last tests here hold every route of
both services to refusing a caller with no credential.
"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.testclient import TestClient

from app.routes import content_safety_api, language_api
from app.routing import Refused, RouteTable


class _Missing(Exception):
    pass


def _finish(reply: Response) -> Response:
    reply.headers["x-finished"] = "yes"
    return reply


async def _gate(request: Request) -> None:
    if "let-in" not in request.query_params:
        raise Refused(JSONResponse({"refused": "gate"}, status_code=401))


def _table(**options) -> TestClient:
    router = RouteTable(prefix="/planted", **options)

    @router.get("/served")
    async def served(request: Request) -> Response:
        if "refuse" in request.query_params:
            raise Refused(JSONResponse({"refused": "handler"}, status_code=400))
        if "missing" in request.query_params:
            raise _Missing("thing")
        if "broken" in request.query_params:
            raise KeyError("not a refusal")
        return JSONResponse({"served": True})

    return TestClient(Starlette(routes=router.routes), raise_server_exceptions=True)


def test_the_gate_runs_before_the_handler_and_its_refusal_is_the_reply():
    client = _table(gate=_gate)
    refused = client.get("/planted/served")
    assert (refused.status_code, refused.json()) == (401, {"refused": "gate"})
    assert client.get("/planted/served?let-in").json() == {"served": True}


def test_the_gate_refuses_before_a_handler_can_refuse():
    refused = _table(gate=_gate).get("/planted/served?refuse")
    assert refused.json() == {"refused": "gate"}


def test_a_refusal_raised_in_a_handler_is_the_reply():
    refused = _table().get("/planted/served?refuse")
    assert (refused.status_code, refused.json()) == (400, {"refused": "handler"})


def test_every_reply_is_finished_a_refusal_included():
    client = _table(gate=_gate, finish=_finish, refusals={_Missing: lambda exc: JSONResponse({}, status_code=404)})
    for query in ("", "?let-in", "?let-in&refuse", "?let-in&missing"):
        assert client.get(f"/planted/served{query}").headers["x-finished"] == "yes", query


def test_a_named_exception_is_worded_and_any_other_is_left_alone():
    worded = {_Missing: lambda exc: JSONResponse({"missing": str(exc)}, status_code=404)}
    client = _table(refusals=worded)
    missing = client.get("/planted/served?missing")
    assert (missing.status_code, missing.json()) == (404, {"missing": "thing"})
    with pytest.raises(KeyError):
        client.get("/planted/served?broken")
    with pytest.raises(_Missing):
        _table().get("/planted/served?missing")


@pytest.mark.parametrize("router", [content_safety_api.router, language_api.router], ids=["content-safety", "language"])
def test_every_route_of_the_service_is_behind_its_gate(client, router):
    """No credential: a 401 from every route, in the service's envelope."""
    assert router.gate is not None
    assert router.routes
    for route in router.routes:
        (method,) = route.methods
        path = route.path.replace("{name}", "list").replace("{item_id}", "item")
        refused = client.request(method, path)
        assert refused.status_code == 401, (method, path)
        assert "code" in refused.json()["error"], (method, path)
