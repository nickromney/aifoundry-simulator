"""Simulator management surface.

Health and startup probes are anonymous; everything under
``/foundry/management`` requires an admin key (``X-Foundry-Admin-Key``)
when admin keys are configured. Deployments, content filters, blocklists and
blocklist items are writable, one URL each with PUT, GET and DELETE (ADR
0002). The config file sets the starting state; runtime writes are
process-local and lost when the app is recreated.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app import SERVICE_NAME, SERVICE_VERSION
from app import management_resources as resources
from app.auth import is_admin
from app.config import ConfigError
from app.faults import FaultError, parse_rule_set
from app.management_resources import Kind, ManagementError
from app.query import parse_limit
from app.state import AppState

router = APIRouter(prefix="/foundry")


def _state(request: Request) -> AppState:
    return request.app.state.foundry


def _admin_gate(request: Request) -> JSONResponse | None:
    if not is_admin(request, _state(request).config):
        return _error(401, "Unauthorized", "Provide a valid admin key in the 'X-Foundry-Admin-Key' header.")
    return None


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


async def _body(request: Request) -> Any:
    try:
        return json.loads(await request.body() or b"null")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ManagementError(422, "InvalidRequestBody", f"The request body is not valid JSON: {exc}") from exc


async def _managed(request: Request, action: Callable[[AppState], Any]) -> Response:
    """Run one resource action behind the admin gate and map its outcome to HTTP.

    ``action`` returns a payload (200), a (status, payload) pair, or None (204).
    """
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    try:
        outcome = action(_state(request))
    except ManagementError as exc:
        return _error(exc.status, exc.code, exc.message)
    if outcome is None:
        return Response(status_code=204)
    if isinstance(outcome, tuple):
        status, payload = outcome
        return JSONResponse(status_code=status, content=payload)
    return JSONResponse(content=outcome)


async def _managed_put(request: Request, action: Callable[[AppState, Any], Any]) -> Response:
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    try:
        body = await _body(request)
    except ManagementError as exc:
        return _error(exc.status, exc.code, exc.message)
    return await _managed(request, lambda state: action(state, body))


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": SERVICE_NAME, "version": SERVICE_VERSION}


@router.get("/startup")
async def startup(request: Request) -> dict[str, object]:
    state = _state(request)
    return {
        "status": "ready",
        "resource": state.config.name,
        "deployments": len(state.config.deployments),
        "uptime_seconds": round(time.time() - state.started_at, 3),
    }


@router.get("/management/status", response_model=None)
async def status(request: Request) -> Response:
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    state = _state(request)
    return JSONResponse(
        content={
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "resource": state.config.name,
            "deployments": len(state.config.deployments),
            "content_filters": sorted(state.config.content_filters),
            "blocklists": state.blocklists.names(),
            "semantic_cache_defaults": resources.cache_payload(state.config.semantic_cache),
            "simulation_triggers": state.config.simulation_triggers,
        }
    )


@router.get("/management/deployments", response_model=None)
async def deployments(request: Request) -> Response:
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    state = _state(request)
    payload = []
    for deployment in state.config.deployments.values():
        cache = state.config.cache_settings_for(deployment)
        payload.append(
            {
                # Every field the deployment resource has, then the two this
                # list reports as they take effect rather than as written.
                **resources.deployment_payload(deployment),
                "dimensions": deployment.dimensions if deployment.kind == "embeddings" else None,
                "semantic_cache": {
                    "enabled": cache.enabled and deployment.kind == "chat",
                    "score_threshold": cache.score_threshold,
                    "ttl_seconds": cache.ttl_seconds,
                    "embeddings_deployment": cache.embeddings_deployment,
                },
            }
        )
    return JSONResponse(content={"deployments": payload})


@router.get("/management/semantic-cache", response_model=None)
async def semantic_cache_stats(request: Request) -> Response:
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    return JSONResponse(content=_state(request).semantic_cache.snapshot())


@router.delete("/management/semantic-cache", response_model=None)
async def semantic_cache_flush(request: Request) -> Response:
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    cleared = _state(request).semantic_cache.flush()
    return JSONResponse(content={"flushed": True, "cleared_entries": cleared})


@router.get("/management/semantic-cache/events", response_model=None)
async def semantic_cache_events(request: Request) -> Response:
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    return JSONResponse(content={"events": _state(request).semantic_cache.events()})


@router.get("/management/content-safety", response_model=None)
async def content_safety_stats(request: Request) -> Response:
    gate = _admin_gate(request)
    if gate is not None:
        return gate
    return JSONResponse(content=_state(request).safety_stats.snapshot())


@router.get("/management/rate-limits", response_model=None)
async def rate_limits(request: Request) -> Response:
    return await _managed(request, lambda state: state.rate_limits.snapshot(state.config.deployments))


# The request log (app/request_log.py): what the console's Monitor pages read.


@router.get("/management/requests", response_model=None)
async def requests_read(request: Request) -> Response:
    def read(state: AppState) -> dict[str, Any]:
        limit = parse_limit(request.query_params.get("limit", "100"), state.requests.capacity)
        if limit is None:
            raise ManagementError(
                422, "InvalidQuery", f"'limit' must be a whole number from 1 to {state.requests.capacity}."
            )
        return state.requests.snapshot(limit, request.query_params.get("deployment"))

    return await _managed(request, read)


@router.delete("/management/requests", response_model=None)
async def requests_clear(request: Request) -> Response:
    return await _managed(request, lambda state: {"cleared": True, "cleared_requests": state.requests.clear()})


# Fault rules: one runtime resource, replaced whole by PUT (app/faults.py).


@router.get("/management/faults", response_model=None)
async def faults_read(request: Request) -> Response:
    return await _managed(request, lambda state: state.faults.snapshot())


@router.put("/management/faults", response_model=None)
async def faults_replace(request: Request) -> Response:
    def replace(state: AppState, body: Any) -> dict[str, Any]:
        try:
            seed, rules = parse_rule_set(body)
        except FaultError as exc:
            raise ManagementError(422, "InvalidFaultRules", str(exc)) from exc
        unknown = sorted({rule.deployment for rule in rules if rule.deployment} - set(state.config.deployments))
        if unknown:
            raise ManagementError(422, "InvalidFaultRules", f"rules name unknown deployment(s): {', '.join(unknown)}")
        state.faults.replace(seed, rules)
        return state.faults.snapshot()

    return await _managed_put(request, replace)


@router.delete("/management/faults", response_model=None)
async def faults_clear(request: Request) -> Response:
    return await _managed(request, lambda state: {"cleared": True, "cleared_rules": state.faults.clear()})


@router.post("/management/reset", response_model=None)
async def reset(request: Request) -> Response:
    """Return to the config file's starting state, dropping everything written or counted since."""

    def run(state: AppState) -> dict[str, Any]:
        try:
            fresh: AppState = request.app.state.reset()
        except ConfigError as exc:
            raise ManagementError(
                409, "BaselineInvalid", f"The config file no longer loads, so nothing was reset: {exc}"
            ) from exc
        # ``state`` is now the retired state. Emptying it reports what was
        # dropped, and the cache flush makes a request still in flight against
        # it discard its answer instead of storing it.
        return {
            "reset": True,
            "resource": fresh.config.name,
            "deployments": len(fresh.config.deployments),
            "content_filters": sorted(fresh.config.content_filters),
            "blocklists": fresh.blocklists.names(),
            "cleared": {
                "semantic_cache_entries": state.semantic_cache.flush(),
                "stored_responses": state.responses.count(),
                "fault_rules": state.faults.clear(),
            },
        }

    return await _managed(request, run)


# Writable resources (ADR 0002). Each kind in the catalogue gets one URL that
# takes PUT, GET and DELETE; the kind supplies the path and the behaviour.


def _register(kind: Kind) -> None:
    path = f"/management/{kind.path}"

    def ids(request: Request) -> tuple[str, ...]:
        return tuple(request.path_params[param] for param in kind.params)

    async def read(request: Request) -> Response:
        return await _managed(request, lambda state: resources.get(state, kind, ids(request)))

    async def write(request: Request) -> Response:
        return await _managed_put(request, lambda state, body: resources.put(state, kind, ids(request), body))

    async def remove(request: Request) -> Response:
        return await _managed(request, lambda state: resources.delete(state, kind, ids(request)))

    for method, handler in (("GET", read), ("PUT", write), ("DELETE", remove)):
        router.add_api_route(path, handler, methods=[method], response_model=None, name=f"{method.lower()}_{kind.name}")


for _kind in resources.KINDS:
    _register(_kind)
