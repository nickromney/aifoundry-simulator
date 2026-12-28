"""The route list each route module builds, for app/main.py to serve on Starlette.

A module declares its routes with the decorators below, in the order they are
to be matched, and ``create_app`` adds each list to the app in turn. Handlers
take the request and read path parameters from ``request.path_params``.

A route answers only the methods it names. Starlette adds HEAD to every GET
route; the simulator never answered HEAD on its API, so it is taken off again.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

Endpoint = Callable[[Request], Awaitable[Response]]
Gate = Callable[[Request], Awaitable[None]]


class Refused(Exception):
    """Raised by a gate, a handler or a check it calls: answer with ``reply`` and stop."""

    def __init__(self, reply: Response) -> None:
        super().__init__(f"refused with {reply.status_code}")
        self.reply = reply


class RouteTable:
    """The routes of one service, and what is the same for all of them.

    ``gate``, when given, runs before every handler and refuses by raising ``Refused``.
    ``refusals`` words an exception a handler lets through, by its type, as the reply to send.
    ``finish``, when given, is applied to every reply the table sends, a refusal included.
    """

    def __init__(
        self,
        prefix: str = "",
        *,
        finish: Callable[[Response], Response] | None = None,
        gate: Gate | None = None,
        refusals: dict[type[Exception], Callable[[Any], Response]] | None = None,
    ) -> None:
        self.prefix = prefix
        self.finish = finish
        self.gate = gate
        self.refusals = refusals or {}
        self.routes: list[Route] = []

    def route(self, method: str, path: str, *, name: str | None = None) -> Callable[[Endpoint], Endpoint]:
        def register(endpoint: Endpoint) -> Endpoint:
            route = Route(self.prefix + path, self._served(endpoint), methods=[method], name=name)
            assert route.methods is not None, "Route sets methods when it is given them"
            route.methods.discard("HEAD")
            self.routes.append(route)
            return endpoint

        return register

    def _worded(self, exc: Exception) -> Response:
        return next(word for kind, word in self.refusals.items() if isinstance(exc, kind))(exc)

    def _served(self, endpoint: Endpoint) -> Endpoint:
        finish, gate, worded = self.finish, self.gate, tuple(self.refusals)

        @functools.wraps(endpoint)
        async def served(request: Request) -> Response:
            try:
                if gate is not None:
                    await gate(request)
                reply = await endpoint(request)
            except Refused as refused:
                reply = refused.reply
            except worded as exc:
                reply = self._worded(exc)
            return reply if finish is None else finish(reply)

        return served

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
