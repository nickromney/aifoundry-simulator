"""Random requests to every route: whatever arrives, the answer is well formed and never a 500.

tests/test_wire_types.py sends each field each wrong type, one at a time.
This sends what nobody listed: a valid body damaged anywhere in its tree,
bytes that are not JSON, and odd queries, path segments and headers.
``make fuzz`` runs it for longer with new requests each time.
"""

from __future__ import annotations

import copy
import json
from typing import Any
from urllib.parse import quote

from hypothesis import given
from hypothesis import strategies as st

from tests import conftest
from tests.conftest import ADMIN_HEADERS, API_HEADERS
from tests.test_wire_types import TARGETS

# Values chosen to break a check that only looks at the type.
AWKWARD = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-(2**70), 2**70),
    st.sampled_from([0, -1, 1e308, -0.0, 5e-324, "", " ", "\x00", "\ud800", "²", "9" * 5000, "a" * 20_000]),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(max_size=20),
)
JSON = st.recursive(
    AWKWARD,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(
            st.one_of(st.text(max_size=5), st.sampled_from(["type", "id", "content", "$ref", "name"])),
            children,
            max_size=4,
        ),
    ),
    max_leaves=10,
)


def places(value: Any, path: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """The path of every member at any depth of a JSON value."""
    members = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    return [found for key, member in members for found in ((*path, key), *places(member, (*path, key)))]


@st.composite
def damaged(draw: st.DrawFn, body: Any) -> Any:
    """``body`` with one to three members, at any depth, replaced, removed, repeated or joined by another."""
    found = copy.deepcopy(body)
    for _ in range(draw(st.integers(1, 3))):
        paths = places(found)
        if not paths:
            return draw(JSON)
        path = draw(st.sampled_from(paths))
        parent = found
        for key in path[:-1]:
            parent = parent[key]
        action = draw(st.sampled_from(["replace", "replace", "remove", "wrap", "add"]))
        if action == "replace":
            parent[path[-1]] = draw(JSON)
        elif action == "remove":
            del parent[path[-1]]
        elif action == "wrap":
            parent[path[-1]] = [parent[path[-1]]] * draw(st.integers(0, 3))
        elif isinstance(parent, dict):
            parent[draw(st.text(max_size=8))] = draw(JSON)
        else:
            parent.append(draw(JSON))
    return found


ROUTE = st.sampled_from(sorted(TARGETS))


def assert_well_formed(response: Any) -> None:
    """A success, or a refusal a client can read: a 4xx with a JSON object that says what was wrong."""
    assert response.status_code < 500, response.text[:500]
    if response.status_code >= 400:
        assert "json" in response.headers["content-type"]
        body = response.json()
        assert isinstance(body, dict)
        said = body.get("error", body)
        assert isinstance(said, dict)
        # ``detail`` is the router's own 404 and 405, for a path or method no route has.
        assert isinstance(said.get("message", said.get("title", said.get("detail"))), str), body


def send(client: Any, route: tuple[str, str], content: bytes, headers: dict[str, str] | None = None) -> Any:
    url, own, _ = TARGETS[route]
    response = client.request(
        route[0], url, headers={**own, "content-type": "application/json", **(headers or {})}, content=content
    )
    restore(client)
    return response


def restore(client: Any) -> None:
    """Undo what a request changed: an accepted fault rule would answer the next one with its own 500."""
    assert client.post("/foundry/management/reset", headers=ADMIN_HEADERS).status_code == 200


@given(data=st.data(), route=ROUTE)
def test_a_damaged_body_is_answered_or_refused(shared_client, data, route):
    body = data.draw(damaged(TARGETS[route][2]))
    # Python writes NaN, Infinity and lone surrogates; json.loads, which the app uses, reads them back.
    assert_well_formed(send(shared_client, route, json.dumps(body).encode()))


@given(route=ROUTE, body=JSON)
def test_any_json_is_answered_or_refused(shared_client, route, body):
    assert_well_formed(send(shared_client, route, json.dumps(body).encode()))


@given(
    route=ROUTE,
    content=st.one_of(
        st.binary(max_size=200),
        st.sampled_from([b"{", b"[" * 100_000, b'{"a":' * 5_000, b'{"model": 1' + b"0" * 5_000 + b"}", b"\xff\xfe{}"]),
    ),
    kind=st.sampled_from(["application/json", "text/plain", "application/json; charset=utf-16", ""]),
)
def test_bytes_that_are_not_json_are_refused(shared_client, route, content, kind):
    assert_well_formed(send(shared_client, route, content, {"content-type": kind}))


def _readable_routes() -> list[tuple[str, str]]:
    application = conftest.create_app(conftest.EXAMPLE_CONFIG)
    return sorted(
        (method, template)
        for route, template in conftest._api_routes(application.routes)
        for method in (route.methods or ())
        if method in ("GET", "DELETE", "POST")
    )


WORDS = st.one_of(
    st.text(min_size=1, max_size=30),
    st.sampled_from(["..", "%", "resp_", "\x00", "²", "a" * 3_000, "gpt-demo", "demo-blocklist"]),
)
QUERY = st.dictionaries(
    st.sampled_from(["api-version", "limit", "order", "after", "before", "deployment", "maxpagesize", "skip", "top"]),
    st.one_of(WORDS, st.sampled_from(["", "0", "-1", "9" * 5_000, "2024-10-21", "asc"])),
    max_size=4,
)
HEADERS = st.dictionaries(
    st.sampled_from(
        ["authorization", "extra-parameters", "x-request-id", "accept", "api-key", "x-ms-client-request-id"]
    ),
    st.one_of(
        st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=40),
        st.sampled_from(["Bearer ", "Bearer a.b.c", "Bearer eyJhbGciOiJub25lIn0.e30.", "pass-through", "drop"]),
    ),
    max_size=3,
)


@given(data=st.data(), route=st.sampled_from(_readable_routes()), query=QUERY, headers=HEADERS)
def test_odd_paths_queries_and_headers_are_answered_or_refused(shared_client, data, route, query, headers):
    method, template = route
    while "{" in template:
        before, _, rest = template.partition("{")
        template = before + quote(data.draw(WORDS), safe="", errors="replace") + rest.partition("}")[2]
    own = ADMIN_HEADERS if template.startswith("/foundry/") else API_HEADERS
    params = {name: value.encode("utf-8", "replace").decode() for name, value in query.items()}
    response = shared_client.request(method, template, params=params, headers={**own, **headers})
    restore(shared_client)
    assert_well_formed(response)
