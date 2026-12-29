"""Hold the simulator to Microsoft's published contracts, operation by operation.

Every request is built from the vendored document, and checked against it
before it is sent, so a refusal of a valid one is the simulator's doing. Each
area returns the checks it made and what it found; a finding is a line of text
that stays the same from run to run, so that contracts/azure/deviations.yml can
name it.

This is conformance to the published contract. Nothing here has seen Azure.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from starlette.applications import Starlette
from starlette.routing import Match
from starlette.testclient import TestClient

from scripts.conformance import operations
from scripts.conformance.contract import Contract, Operation, Schema, contract
from scripts.conformance.operations import CALLS, KEY, SURFACES, Call, Reply, Surface
from scripts.conformance.samples import fitting, unfitting, variants

ADMIN = {"X-Foundry-Admin-Key": "conformance-admin"}
EVENT_STREAM = "text/event-stream"
RATE_HEADERS = tuple(
    f"x-ratelimit-{what}-{unit}" for what in ("limit", "remaining", "reset") for unit in ("requests", "tokens")
)
# https://learn.microsoft.com/en-us/azure/ai-services/content-safety/concepts/response-codes
CONTENT_SAFETY = "content-safety-2024-09-01"
BODY_CODE, NAME_CODE, MISSING_CODE = "InvalidRequestBody", "InvalidResourceName", "ResourceNotFound"


@dataclass
class Area:
    """One kind of check on one operation."""

    contract: str
    operation: str
    name: str
    checks: int = 0
    findings: set[str] = field(default_factory=set)

    def check(self, *found: str | None) -> None:
        self.checks += 1
        self.findings.update(line for line in found if line)


class Subject:
    """One operation of one document, and the client that asks for it."""

    def __init__(self, client: TestClient, surface: Surface, key: str) -> None:
        self.client = client
        self.surface = surface
        self.contract: Contract = contract(surface.contract)
        self.operation: Operation = self.contract.operations[key]
        self.key = key
        self.call: Call = CALLS[surface.contract][key]
        self.request = self.contract.request(self.operation)
        self.failure = self.contract.failure(self.operation)

    # --- Sending

    def path(self) -> dict[str, str]:
        return dict(self.call.path(self.client, self.surface.prefix))

    def send(
        self,
        body: Any = None,
        *,
        path: dict[str, str] | None = None,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        content: str | None = None,
    ) -> Reply:
        path = self.path() if path is None else path
        url = self.surface.prefix + self.operation.path.format(**path)
        query = dict(self.surface.query) if query is None else query
        extra: dict[str, Any] = {"content": content} if content is not None else {}
        if body is not None:
            extra["json"] = body
        if self.operation.method == "patch":
            headers = {"content-type": "application/merge-patch+json", **(headers or {})}
        return self.client.request(self.operation.method.upper(), url, params=query, headers=headers, **extra)

    def valid(self, body: dict[str, Any]) -> dict[str, Any]:
        """``body``, once the contract has agreed that it is valid."""
        assert self.request is not None
        problems = self.contract.problems(self.request, body, sent=True)
        assert not problems, f"{self.surface.contract} {self.key}: the suite's own request is not valid: {problems}"
        return body

    # --- Judging

    def status(self, area: Area, status: int, what: str, statuses: tuple[int, ...]) -> bool:
        """Whether a request that must not be served was refused, with the documented status if there is one."""
        if status < 400:
            area.check(f"{what}: taken ({status})")
            return False
        wanted = status in statuses if statuses else status < 500
        area.check(None if wanted else f"{what}: status {status} where {_or(statuses)} is documented")
        return True

    def judge(self, area: Area, schema: Schema | None, value: Any, what: str) -> None:
        if schema is None:
            return
        area.check(*(f"{what} {line}" for line in self.contract.problems(schema, value)))
        area.check(*(f"{what} {line}" for line in self.contract.undocumented(schema, value)))

    def headers(self, area: Area, documented: Schema, reply: Reply, what: str) -> None:
        for name, header in documented.get("headers", {}).items():
            # The project document lists x-agent-session-id on every reply, and says which replies have it.
            if "Only present for hosted agent responses" in header.get("description", ""):
                continue
            area.check(None if name in reply.headers else f"{what} header: no '{name}'")

    def answered(self, area: Area, reply: Reply) -> None:
        """A reply to a valid request: a documented status, its headers and its body."""
        documented = self.contract.success(self.operation)
        if reply.status_code not in documented:
            area.check(f"reply status: {reply.status_code} to a valid request")
            return
        response = documented[reply.status_code]
        self.headers(area, response, reply, "reply")
        if reply.headers.get("content-type", "").startswith(EVENT_STREAM):
            self.streamed(area, reply)
            return
        schema = self.contract.body(response)
        if schema is None:
            area.check(f"reply body: {len(reply.content)} bytes where none is documented" if reply.content else None)
            return
        self.judge(area, schema, reply.json(), "reply")

    def refused(self, area: Area, reply: Reply, what: str, statuses: tuple[int, ...]) -> None:
        """A reply to a request that must not be served."""
        if not self.status(area, reply.status_code, what, statuses) or self.failure is None:
            return
        self.headers(area, self.failure, reply, "refusal")
        try:
            body = reply.json()
        except ValueError:
            area.check("refusal body: not JSON")
            return
        self.judge(area, self.contract.body(self.failure), body, "refusal")

    def coded(self, area: Area, reply: Reply, what: str, code: str) -> None:
        """Content Safety is the one surface whose error codes Microsoft lists for each cause."""
        if self.surface.contract == CONTENT_SAFETY and reply.status_code >= 400:
            sent = reply.json().get("error", {}).get("code")
            area.check(None if sent == code else f"{what}: code '{sent}' where '{code}' is documented")

    def streamed(self, area: Area, reply: Reply) -> None:
        (chat_stream if self.key.endswith("chat/completions") else responses_stream)(self, area, reply)


def _or(statuses: tuple[int, ...]) -> str:
    return " or ".join(map(str, statuses)) or "a 4xx"


# --- Streams ---------------------------------------------------------------


def _chunk_schema(subject: Subject) -> Schema | None:
    """The chunk of a chat stream; the project document does not describe one."""
    found = subject.surface.contract
    if found == "azure-openai-2024-10-21":
        return {"$ref": "#/components/schemas/createChatCompletionStreamResponse"}
    if found == "openai-v1":
        success = subject.contract.success(subject.operation)[200]
        return (subject.contract.body(success) or {})["anyOf"][1]
    if found.startswith("model-inference"):
        return {"$ref": "#/definitions/StreamingChatCompletionsUpdate"}
    return None


def chat_stream(subject: Subject, area: Area, reply: Reply) -> None:
    """Data-only events, each a chunk, ended by ``data: [DONE]``, as the ``stream`` field's description has it."""
    events = [event for event in reply.text.split("\n\n") if event]
    area.check(
        None if all(event.startswith("data: ") for event in events) else "stream: an event that is not data-only"
    )
    area.check(None if events and events[-1] == "data: [DONE]" else "stream: does not end with 'data: [DONE]'")
    judge_chunks(subject, area, [json.loads(e.removeprefix("data: ")) for e in events if e != "data: [DONE]"])


def judge_chunks(subject: Subject, area: Area, chunks: list[dict[str, Any]]) -> None:
    area.check(None if len({chunk.get("id") for chunk in chunks}) == 1 else "stream: chunks do not share an id")
    schema = _chunk_schema(subject)
    for chunk in chunks if schema else ():
        subject.judge(area, schema, chunk, "stream")


def _event_schema(subject: Subject, name: str) -> Schema | None:
    """The schema of one named event. The v1 document leaves the closing events of a stream without a name or a schema
    where it lists the stream's items, so those are looked up among its event types."""
    documented = subject.contract.success(subject.operation)[200]["content"][EVENT_STREAM]
    if "schema" in documented:
        return documented["schema"]
    for branch in documented["itemSchema"]["oneOf"]:
        if branch["properties"].get("event", {}).get("const") == name:
            return branch["properties"]["data"]["contentSchema"]
    named = subject.contract.document["components"]["schemas"]["OpenAI.ResponseStreamEvent"]["discriminator"]["mapping"]
    return {"$ref": named[name]} if name in named else None


def responses_stream(subject: Subject, area: Area, reply: Reply) -> None:
    """Named events, each the type its data gives, numbered in order."""
    values = []
    for event in filter(None, reply.text.split("\n\n")):
        named, _, data = event.partition("\n")
        values.append(json.loads(data.removeprefix("data: ")))
        name = named.removeprefix("event: ")
        area.check(None if values[-1].get("type") == name else f"stream: event '{name}' carries another type")
    judge_events(subject, area, values)


def judge_events(subject: Subject, area: Area, values: list[dict[str, Any]]) -> None:
    for value in values:
        schema = _event_schema(subject, value["type"])
        area.check(None if schema else f"stream: event '{value['type']}' is not documented")
        subject.judge(area, schema, value, f"stream {value['type']}")
    numbers = [value.get("sequence_number", -1) for value in values]
    area.check(None if numbers == sorted(set(numbers)) else "stream: sequence numbers do not rise")


# --- Areas -----------------------------------------------------------------


def replies(subject: Subject, area: Area) -> None:
    """Valid requests, each answered with a documented status, headers and body."""
    if subject.call.body is None:
        subject.answered(area, subject.send())
        return
    for body in [subject.call.body, *subject.call.also.values()]:
        subject.answered(area, subject.send(subject.valid(body)))


def request_fields(subject: Subject, area: Area) -> None:
    """Every documented field of the body, given a valid value, is taken, and so is every documented value of an enum."""
    if subject.request is None or subject.call.body is None:
        return
    for name, schema in sorted(subject.contract.properties(subject.request).items()):
        if name in subject.call.body:
            enum_values(subject, area, name, schema, subject.call.body)
            continue
        value = operations.existing(subject.client, subject.key, name) or operations.value_for(subject.key, name)
        value = fitting(subject.contract, schema) if value is None else value
        body = subject.valid({**subject.call.body, **operations.beside(subject.key, name), name: value})
        reply = subject.send(body)
        if reply.status_code >= 400:
            area.check(f"field '{name}': refused ({reply.status_code})")
        else:
            area.check()
            subject.answered(area, reply)
            enum_values(subject, area, name, schema, body)


def enum_values(subject: Subject, area: Area, name: str, schema: Schema, body: dict[str, Any]) -> None:
    """The values of each enum in one field that ``body`` does not send."""
    for what, value in variants(subject.contract, schema, body[name]):
        changed = {**body, name: value}
        if subject.contract.problems(subject.request or {}, changed, sent=True):
            continue
        reply = subject.send(changed)
        if reply.status_code >= 400:
            area.check(f"field '{name}' as {what}: refused ({reply.status_code})")
        else:
            area.check()
            subject.answered(area, reply)


def query_options(subject: Subject, area: Area) -> None:
    """Every documented optional query parameter, given a valid value, is taken."""
    for parameter in subject.contract.parameters(subject.operation, "query"):
        name = parameter["name"]
        if name == "api-version":
            continue
        value = _option(subject.contract, parameter)
        if value is None:
            continue
        reply = subject.send(subject.call.body, query={**subject.surface.query, name: value})
        if reply.status_code >= 400:
            area.check(f"query '{name}': refused ({reply.status_code})")
        else:
            subject.answered(area, reply)


def _option(document: Contract, parameter: Schema) -> str | None:
    """A query value; none for an ``after`` or ``before``, which has to name an item that exists."""
    if parameter["name"] in ("after", "before"):
        return None
    value = fitting(document, parameter.get("schema", parameter))
    value = value[0] if isinstance(value, list) else value
    return str(value).lower() if isinstance(value, bool) else str(value)


def _invalid_bodies(subject: Subject) -> Iterator[tuple[str, dict[str, Any]]]:
    assert subject.request is not None and subject.call.body is not None
    base = subject.call.body
    for name in subject.contract.required(subject.request):
        yield f"body without '{name}'", {key: value for key, value in base.items() if key != name}
    for name, schema in sorted(subject.contract.properties(subject.request).items()):
        value = unfitting(subject.contract, schema)
        body = {**base, **operations.beside(subject.key, name), name: value}
        if value is not None and subject.contract.problems(subject.request, body, sent=True):
            yield f"wrong type for '{name}'", body


def invalid_requests(subject: Subject, area: Area) -> None:
    """Bodies the contract refuses: a required field missing, a field of the wrong type, not JSON at all."""
    if subject.request is None or subject.call.body is None:
        return
    statuses = subject.surface.invalid
    for what, body in _invalid_bodies(subject):
        reply = subject.send(body)
        subject.refused(area, reply, what, statuses)
        subject.coded(area, reply, what, BODY_CODE)
    reply = subject.send(content="{not json", headers={"content-type": "application/json"})
    subject.refused(area, reply, "body that is not JSON", statuses)
    subject.coded(area, reply, "body that is not JSON", BODY_CODE)


def credentials(subject: Subject, area: Area) -> None:
    """No key, and a key that is not one."""
    statuses = (401,) if subject.surface.statuses else ()
    for what, key in (("no key", ""), ("wrong key", "not-a-key")):
        headers = {subject.surface.key_header: key, "api-key": key}
        subject.refused(area, subject.send(subject.call.body, headers=headers), what, statuses)


def _elsewhere(subject: Subject) -> Iterator[tuple[str, dict[str, Any] | None, dict[str, str]]]:
    """Requests for something that is not there: a deployment, or whatever a path names."""
    path, body = subject.path(), subject.call.body
    if subject.call.names == "model" and body is not None:
        yield "unknown deployment", {**body, "model": "no-such-deployment"}, path
    used = [name for name in path if f"{{{name}}}" in subject.operation.path]
    for name in used:
        what = "unknown deployment" if name == "deployment-id" else f"unknown {name}"
        yield what, body, {**path, name: operations.ABSENT.get(name, "no-such-name")}


# Asking for one of these by a new name makes it.
CREATES = "PATCH /text/blocklists/{blocklistName}"


def names_and_versions(subject: Subject, area: Area) -> None:
    """A name that is not there, and an ``api-version`` that is absent or not served."""
    statuses = (404,) if subject.surface.statuses else ()
    for what, body, path in _elsewhere(subject):
        if subject.key != CREATES:
            reply = subject.send(body, path=path)
            subject.refused(area, reply, what, statuses)
            subject.coded(area, reply, what, MISSING_CODE)
    if subject.key == CREATES:
        reply = subject.send(subject.call.body, path={"blocklistName": "not a name"})
        subject.refused(area, reply, "a name with a space", ())
        subject.coded(area, reply, "a name with a space", NAME_CODE)
    version = next(
        (p for p in subject.contract.parameters(subject.operation, "query") if p["name"] == "api-version"), None
    )
    if version is None:
        return
    subject.refused(
        area, subject.send(subject.call.body, query={"api-version": "1999-01-01"}), "unserved api-version", statuses
    )
    if version.get("required"):
        subject.refused(area, subject.send(subject.call.body, query={}), "no api-version", ())


def streaming(subject: Subject, area: Area) -> None:
    """A streamed answer to a plain request, and the usage chunk where the contract has one."""
    if not (subject.key.endswith("chat/completions") or subject.key.endswith("/responses")):
        return
    if subject.request is None or subject.call.body is None:
        return
    body = subject.valid({**subject.call.body, "stream": True})
    reply = subject.send(body)
    area.check(
        None if reply.headers.get("content-type", "").startswith(EVENT_STREAM) else "stream: not an event stream"
    )
    subject.answered(area, reply)
    options = subject.contract.properties(subject.request).get("stream_options")
    if options is None or not subject.key.endswith("chat/completions"):
        return
    reply = subject.send(subject.valid({**body, "stream_options": {"include_usage": True}}))
    last = json.loads(reply.text.split("\n\n")[-3].removeprefix("data: "))
    area.check(None if last["choices"] == [] and last.get("usage") else "stream: no usage chunk before 'data: [DONE]'")


def rate_headers(area: Area, headers: Mapping[str, str]) -> None:
    for name in RATE_HEADERS:
        area.check(None if headers.get(name, "").isdigit() else f"answer header: no '{name}'")


def retry_header(area: Area, headers: Mapping[str, str]) -> None:
    area.check(None if headers.get("retry-after-ms", "").isdigit() else "429 header: no 'retry-after-ms'")


def rate_limits(subject: Subject, area: Area) -> None:
    """The headers Microsoft documents on every Azure OpenAI call, and on the 429 of a spent deployment."""
    if subject.call.limited is None or not subject.surface.statuses:
        return
    subject.client.post("/foundry/management/reset", headers=ADMIN)
    spent = "gpt-spent" if subject.call.limited == "chat" else "embed-spent"
    path, body = subject.path(), dict(subject.call.body or {})
    if subject.call.names == "model":
        body["model"] = spent
    else:
        path["deployment-id"] = spent
    if "input" in body:
        body["input"] = "x" * 24
    first = subject.send(body, path=path)
    area.check(None if first.status_code == 200 else f"rate limit: the first request got {first.status_code}")
    rate_headers(area, first.headers)
    second = subject.send(body, path=path)
    second = second if second.status_code == 429 else subject.send(body, path=path)
    subject.refused(area, second, "spent deployment", (429,))
    retry_header(area, second.headers)


def content_filter(subject: Subject, area: Area) -> None:
    """A blocked prompt: 400 with ``content_filter``, in the documented error body."""
    if subject.call.limited != "chat" or subject.call.body is None:
        return
    harmful = "please [simulate:violence=6]"
    body = dict(subject.call.body)
    body |= {"input": harmful} if "input" in body else {"messages": [{"role": "user", "content": harmful}]}
    reply = subject.send(subject.valid(body))
    subject.refused(area, reply, "blocked prompt", (400,))
    sent = reply.json()
    code = sent.get("error", sent).get("code")
    area.check(
        None if code == "content_filter" else f"blocked prompt: code '{code}' where 'content_filter' is documented"
    )


AREAS: dict[str, Callable[[Subject, Area], None]] = {
    "valid requests": replies,
    "request fields": request_fields,
    "query options": query_options,
    "invalid requests": invalid_requests,
    "credentials": credentials,
    "names and versions": names_and_versions,
    "streaming": streaming,
    "rate limits": rate_limits,
    "content filter": content_filter,
}


def implemented() -> list[tuple[str, str]]:
    return [(name, key) for name in SURFACES for key in CALLS[name]]


def examine(client: TestClient, name: str, key: str) -> list[Area]:
    """Every check on one implemented operation."""
    subject = Subject(client, SURFACES[name], key)
    found = []
    for title, run in AREAS.items():
        area = Area(name, key, title)
        try:
            run(subject, area)
        except AssertionError:
            raise  # The suite's own mistake: a request it calls valid is not.
        except Exception as error:
            # A reply too far from the contract to go on with. It counts against this operation and no other.
            area.check(f"{title}: could not go on ({type(error).__name__}: {error})")
        if area.checks:
            found.append(area)
    return found


def not_implemented() -> list[tuple[str, str]]:
    return [(name, key) for name in SURFACES for key in contract(name).operations if key not in CALLS[name]]


def probe(client: TestClient, name: str, key: str) -> int:
    """The status of a request for an operation the simulator does not have. It must be a refusal, never an answer."""
    method, _, path = key.partition(" ")
    surface = SURFACES[name]
    body = {} if method in ("POST", "PUT", "PATCH") else None
    return client.request(method, surface.prefix + path, params=surface.query, json=body).status_code


def served(client: TestClient, name: str, key: str) -> bool:
    """Whether one of the simulator's routes takes this operation, whatever it answers.

    A probe cannot tell: its empty body and made-up names are refused by a route that is there, too.
    """
    method, _, path = key.partition(" ")
    # The app drops a project's prefix before it routes a request.
    paths = {SURFACES[name].prefix + path, path}
    scopes = [{"type": "http", "method": method, "path": path, "headers": []} for path in paths]
    routes = cast(Starlette, client.app).routes
    return any(route.matches(scope)[0] is Match.FULL for route in routes for scope in scopes)


def client_headers() -> dict[str, str]:
    return {"api-key": KEY, "Ocp-Apim-Subscription-Key": KEY}
