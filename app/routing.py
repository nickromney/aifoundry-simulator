"""The route list each route module builds, for app/main.py to serve on Starlette.

A module declares its routes with the decorators below, in the order they are
to be matched, and ``create_app`` adds each list to the app in turn. Handlers
take the request and read path parameters from ``request.path_params``.

A route answers only the methods it names. Starlette adds HEAD to every GET
route; the simulator never answered HEAD on its API, so it is taken off again.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

Endpoint = Callable[[Request], Awaitable[Response]]


class RouteTable:
    """``finish``, when given, is applied to every reply the table's handlers return."""

    def __init__(self, prefix: str = "", *, finish: Callable[[Response], Response] | None = None) -> None:
        self.prefix = prefix
        self.finish = finish
        self.routes: list[Route] = []

    def route(self, method: str, path: str, *, name: str | None = None) -> Callable[[Endpoint], Endpoint]:
        def register(endpoint: Endpoint) -> Endpoint:
            route = Route(self.prefix + path, self._finished(endpoint), methods=[method], name=name)
            assert route.methods is not None, "Route sets methods when it is given them"
            route.methods.discard("HEAD")
            # Starlette ends the pattern with "$", which also matches before a final line break.
            pattern = route.path_regex.pattern
            assert pattern.endswith("$"), "Starlette anchors a route's pattern with $"
            route.path_regex = re.compile(pattern[:-1] + r"\Z")
            self.routes.append(route)
            return endpoint

        return register

    def _finished(self, endpoint: Endpoint) -> Endpoint:
        finish = self.finish
        if finish is None:
            return endpoint

        @functools.wraps(endpoint)
        async def finished(request: Request) -> Response:
            return finish(await endpoint(request))

        return finished

    def get(self, path: str) -> Callable[[Endpoint], Endpoint]:
        return self.route("GET", path)

    def post(self, path: str) -> Callable[[Endpoint], Endpoint]:
        return self.route("POST", path)

    def put(self, path: str) -> Callable[[Endpoint], Endpoint]:
        return self.route("PUT", path)

    def patch(self, path: str) -> Callable[[Endpoint], Endpoint]:
        return self.route("PATCH", path)

    def delete(self, path: str) -> Callable[[Endpoint], Endpoint]:
        return self.route("DELETE", path)
