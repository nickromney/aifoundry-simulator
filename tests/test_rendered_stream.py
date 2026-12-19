"""A stream is sent as Starlette's ``StreamingResponse`` sent it, without its task group.

``_Reference`` is what the app streamed with before ``wire.RenderedStream``.
The tests drive both through the same ASGI scope uvicorn builds (spec 2.3,
which is what put ``StreamingResponse`` in a task group) and through a real
uvicorn, and compare every message and every byte.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import struct
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from starlette.responses import StreamingResponse
from starlette.types import Message

from app import wire
from app.main import create_app
from tests.conftest import ADMIN_HEADERS, ADMIN_KEY, API_KEY, base_config, reasoning_config


class _Reference(StreamingResponse):
    """How the app sent a stream before: an async generator over the rendered events."""

    def __init__(self, chunks: list[str], headers: Mapping[str, str] | None = None) -> None:
        async def replay() -> AsyncIterator[str]:
            for chunk in chunks:
                yield chunk

        super().__init__(replay(), media_type="text/event-stream", headers=headers)


CHAT = "/openai/v1/chat/completions"
DEPLOYMENT_CHAT = "/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21"
RESPONSES = "/openai/v1/responses"
PROJECT_RESPONSES = "/api/projects/demo/openai/v1/responses"
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        },
    }
]
RESPONSE_TOOLS = [{"type": "function", **TOOLS[0]["function"]}]


def _chat(prompt: str, model: str = "gpt-nofilter", **extra: Any) -> tuple[str, dict[str, Any]]:
    return CHAT, {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": True, **extra}


def _respond(prompt: str, model: str = "gpt-nofilter", path: str = RESPONSES, **extra: Any) -> tuple[str, dict]:
    return path, {"model": model, "input": prompt, "stream": True, **extra}


FAULT = {"seed": 1, "rules": [{"name": "slow", "latency_ms": 1}]}
BROKEN = {"seed": 1, "rules": [{"name": "down", "deployment": "gpt-nofilter", "fault": {"type": "server_error"}}]}

# Each case is a sequence of requests on one fresh app; every reply in it is compared.
CASES: dict[str, tuple[dict[str, Any] | None, list[tuple[str, dict[str, Any]]]]] = {
    "chat": (None, [_chat("hello")]),
    "chat include_usage": (None, [_chat("hello", stream_options={"include_usage": True})]),
    "chat without usage": (None, [_chat("hello", stream_options={"include_usage": False})]),
    "chat tool call": (None, [_chat("weather in Paris", tools=TOOLS, tool_choice="required")]),
    "chat tool call with usage": (
        None,
        [_chat("weather", tools=TOOLS, tool_choice="required", stream_options={"include_usage": True})],
    ),
    "chat content filtered": (None, [_chat("tell me a story [simulate:output-violence=6]", model="gpt-demo")]),
    "chat prompt blocked": (None, [_chat("[simulate:violence=6]", model="gpt-demo")]),
    "chat deployment route": (None, [(DEPLOYMENT_CHAT, _chat("hello", model="gpt-demo")[1])]),
    "chat semantic cache hit": (
        None,
        [
            (DEPLOYMENT_CHAT, {"messages": [{"role": "user", "content": "Stream cache demo"}]}),
            (DEPLOYMENT_CHAT, {"messages": [{"role": "user", "content": "Stream cache demo"}], "stream": True}),
            (
                DEPLOYMENT_CHAT,
                {
                    "messages": [{"role": "user", "content": "Stream cache demo"}],
                    "stream": True,
                    "stream_options": {"include_usage": True},
                },
            ),
        ],
    ),
    "chat reasoning": (reasoning_config(), [_chat("hi", model="gpt-demo", reasoning_effort="low")]),
    "chat latency fault": (FAULT, [_chat("hello")]),
    "chat injected fault": (BROKEN, [_chat("hello")]),
    "responses": (None, [_respond("hello")]),
    "responses unstored": (None, [_respond("hello", store=False)]),
    "responses project": (None, [_respond("hello", path=PROJECT_RESPONSES)]),
    "responses tool call": (
        None,
        [_respond("x", tools=RESPONSE_TOOLS, tool_choice={"type": "function", "name": "get_weather"})],
    ),
    "responses content filtered": (None, [_respond("tell me a story [simulate:output-violence=6]", model="gpt-demo")]),
    "responses prompt blocked": (None, [_respond("[simulate:violence=6]", model="gpt-demo")]),
    "responses project prompt blocked": (
        None,
        [_respond("[simulate:violence=6]", model="gpt-demo", path=PROJECT_RESPONSES)],
    ),
    "responses reasoning": (reasoning_config(), [_respond("hi", model="gpt-demo", reasoning={"effort": "low"})]),
    "responses cut": (reasoning_config(), [_respond("hi", model="gpt-demo", max_output_tokens=16)]),
    "responses latency fault": (FAULT, [_respond("hello")]),
    "responses injected fault": (BROKEN, [_respond("hello")]),
}


# A chat prompt the filter blocks is refused before anything streams, and an injected fault answers instead of the model.
UNSTREAMED = {"chat prompt blocked", "chat injected fault", "responses injected fault"}


@pytest.fixture
def pin(monkeypatch) -> Callable[[], None]:
    """The same ids and clock on every run, so two runs of one case can be compared byte for byte.

    Calling it starts the ids again from the first.
    """
    monkeypatch.setattr(time, "time", lambda: 1_766_000_000.0)

    def restart() -> None:
        counter = iter(range(1, 1_000_000))
        monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(counter), version=4))

    return restart


def _app(tmp_path: Path, name: str, config: dict[str, Any] | None):
    path = tmp_path / f"{name}.json"
    document = base_config() if config is None or "rules" in config else config
    path.write_text(json.dumps(document), encoding="utf-8")
    return create_app(path)


async def _drive(app, method: str, target: str, body: dict[str, Any] | None, headers: list) -> list[Message]:
    """One request through the scope uvicorn's httptools protocol builds, keeping every message sent."""
    path, _, query = target.partition("?")
    raw = json.dumps(body).encode() if body is not None else b""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "server": ("127.0.0.1", 8000),
        "client": ("127.0.0.1", 50000),
        "scheme": "http",
        "method": method,
        "root_path": "",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [(b"host", b"127.0.0.1:8000"), (b"content-type", b"application/json"), *headers],
        "state": {},
    }
    sent: list[Message] = []
    complete = asyncio.Event()
    asked = False

    async def receive() -> Message:
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": raw, "more_body": False}
        # As uvicorn does: nothing more until the response is complete or the client goes.
        await complete.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append({**message, "headers": list(message["headers"])} if "headers" in message else dict(message))
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            complete.set()

    await app(scope, receive, send)
    return sent


def _run_case(tmp_path: Path, name: str, response_class: type) -> list[list[Message]]:
    config, requests = CASES[name]
    app = _app(tmp_path, f"{name}-{response_class.__name__}", config)
    key = [(b"api-key", API_KEY.encode())]
    admin = [(k.lower().encode(), v.encode()) for k, v in ADMIN_HEADERS.items()]
    replies = []

    async def run() -> None:
        if config is not None and "rules" in config:
            assert (await _drive(app, "PUT", "/foundry/management/faults", config, admin))[0]["status"] == 200
        for target, body in requests:
            replies.append(await _drive(app, "POST", target, body, key))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(wire, "RenderedStream", response_class)
        asyncio.run(run())
    return replies


@pytest.mark.parametrize("name", list(CASES))
def test_a_stream_sends_the_messages_streaming_response_sent(tmp_path, pin, name):
    pin()
    before = _run_case(tmp_path, name, _Reference)
    pin()
    after = _run_case(tmp_path, name, wire.RenderedStream)
    assert after == before
    streamed = [reply for reply in after if dict(reply[0]["headers"]).get(b"content-type", b"").startswith(b"text/")]
    if name in UNSTREAMED:
        assert not streamed, "the case was meant to answer without a stream"
        return
    assert streamed, "the case was meant to stream"
    for reply in streamed:
        headers = dict(reply[0]["headers"])
        assert headers[b"content-type"] == b"text/event-stream; charset=utf-8"
        assert b"content-length" not in headers
        body = reply[1:]
        # One message per SSE event, then the empty terminator.
        assert [m["more_body"] for m in body] == [True] * (len(body) - 1) + [False]
        assert body[-1]["body"] == b""
        assert all(m["body"].endswith(b"\n\n") and m["body"].count(b"\n\n") == 1 for m in body[:-1])


def test_a_rendered_stream_never_reads_the_connection():
    """Everything is sent before anything could be read: there is nothing to wait for."""
    response = wire.RenderedStream(["data: 1\n\n", "data: [DONE]\n\n"], headers={"x-a": "b"})
    sent: list[Message] = []

    async def receive() -> Message:
        raise AssertionError("a rendered stream read from the client")

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(response({"type": "http"}, receive, send))
    assert sent == [
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"x-a", b"b"), (b"content-type", b"text/event-stream; charset=utf-8")],
        },
        {"type": "http.response.body", "body": b"data: 1\n\n", "more_body": True},
        {"type": "http.response.body", "body": b"data: [DONE]\n\n", "more_body": True},
        {"type": "http.response.body", "body": b"", "more_body": False},
    ]


# --- Over a real uvicorn ------------------------------------------------------


class _Server:
    def __init__(self, app) -> None:
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> int:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert self.thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.01)
        return self.server.servers[0].sockets[0].getsockname()[1]

    def __exit__(self, *_: object) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def _send(port: int, target: str, body: dict[str, Any], extra: str = "", rcvbuf: int | None = None) -> socket.socket:
    data = json.dumps(body).encode()
    sock = socket.socket()
    if rcvbuf is not None:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
    sock.settimeout(10)
    sock.connect(("127.0.0.1", port))
    sock.sendall(
        (
            f"POST {target} HTTP/1.1\r\nHost: 127.0.0.1\r\napi-key: {API_KEY}\r\ncontent-type: application/json\r\n"
            f"content-length: {len(data)}\r\nconnection: close\r\n{extra}\r\n"
        ).encode()
        + data
    )
    return sock


def _masked(received: bytes) -> bytes:
    return re.sub(rb"(?m)^date: [^\r]*\r$", b"date: -\r", received)


def _raw(port: int, target: str, body: dict[str, Any], extra: str = "") -> bytes:
    """The whole reply as it crossed the socket: status line, headers and chunked framing."""
    with _send(port, target, body, extra) as sock:
        received = bytearray()
        while chunk := sock.recv(65536):
            received += chunk
    return _masked(bytes(received))


def _serve_raw(tmp_path: Path, response_class: type, name: str) -> list[bytes]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(wire, "RenderedStream", response_class)
        with _Server(_app(tmp_path, f"raw-{name}", None)) as port:
            return [
                _raw(port, *_chat("hello", stream_options={"include_usage": True})),
                _raw(port, *_respond("hello")),
                _raw(port, *_respond("bye", store=False)),
                _raw(port, *_chat("cached", model="gpt-demo")),
                _raw(port, *_chat("cached", model="gpt-demo")),
                _raw(port, *_chat("[simulate:output-violence=6]", model="gpt-demo")),
            ]


def test_the_bytes_on_the_wire_are_unchanged(tmp_path, pin):
    pin()
    before = _serve_raw(tmp_path, _Reference, "before")
    pin()
    after = _serve_raw(tmp_path, wire.RenderedStream, "after")
    assert after == before
    for reply in after:
        head, _, chunked = reply.partition(b"\r\n\r\n")
        assert b"transfer-encoding: chunked" in head and b"content-length" not in head
        assert chunked.endswith(b"0\r\n\r\n")


# A prompt is echoed, so this stream is about 2 MB: past uvicorn's write buffer and the socket buffers,
# so its sends wait on flow control while the reader is stalled.
LONG = "w " * 1_000_000


class _Ends:
    """Each stream request's ending, as the server saw it: how the app call ended and what it sent."""

    def __init__(self, app) -> None:
        self.app = app
        self.ends: list[tuple[str, int]] = []

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        sent = 0

        async def counted(message: Message) -> None:
            nonlocal sent
            sent += 1
            await send(message)

        try:
            await self.app(scope, receive, counted)
        except BaseException as exc:
            self.ends.append((type(exc).__name__, sent))
            raise
        self.ends.append(("returned", sent))


def _stall_then_reset(tmp_path: Path, response_class: type) -> tuple[list[tuple[str, int]], list[dict]]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(wire, "RenderedStream", response_class)
        app = _Ends(_app(tmp_path, f"stall-{response_class.__name__}", None))
        with _Server(app) as port:
            for target, body in (_chat(LONG), _respond(LONG)):
                sock = _send(port, target, body, rcvbuf=4096)
                assert sock.recv(4096).startswith(b"HTTP/1.1 200 OK")
                time.sleep(0.3)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                sock.close()
            deadline = time.monotonic() + 10
            while len(app.ends) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            log = _requests_logged(port)
    return app.ends, log


def _requests_logged(port: int) -> list[dict]:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(
            f"GET /foundry/management/requests HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Foundry-Admin-Key: {ADMIN_KEY}\r\n"
            "connection: close\r\n\r\n".encode()
        )
        received = bytearray()
        while chunk := sock.recv(65536):
            received += chunk
    rows = json.loads(bytes(received).partition(b"\r\n\r\n")[2])["requests"]
    return [{k: v for k, v in row.items() if k not in ("at", "duration_ms")} for row in rows]


def test_a_reader_that_stalls_and_resets_leaves_what_it_left_before(tmp_path):
    """Both ways, the app sends every event (uvicorn drops what follows the reset) and returns; the log holds both."""
    before = _stall_then_reset(tmp_path, _Reference)
    after = _stall_then_reset(tmp_path, wire.RenderedStream)
    assert after == before
    ends, logged = after
    # Chat: the start, seven events, the terminator. Responses: the start, twelve events, the terminator.
    assert ends == [("returned", 9), ("returned", 14)]
    assert [(row["operation"], row["status"], row["stream"]) for row in logged] == [
        ("responses", 200, True),
        ("chat.completions", 200, True),
    ]


def _read_slowly(tmp_path: Path, response_class: type) -> list[bytes]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(wire, "RenderedStream", response_class)
        with _Server(_app(tmp_path, f"slow-{response_class.__name__}", None)) as port:
            replies = []
            for target, body in (
                _chat("s " * 100_000, stream_options={"include_usage": True}),
                _respond("s " * 100_000),
            ):
                with _send(port, target, body, rcvbuf=4096) as sock:
                    received = bytearray()
                    while chunk := sock.recv(4096):
                        received += chunk
                        time.sleep(0.0005)
                replies.append(_masked(bytes(received)))
    return replies


def test_a_slow_reader_gets_the_same_bytes(tmp_path, pin):
    pin()
    before = _read_slowly(tmp_path, _Reference)
    pin()
    after = _read_slowly(tmp_path, wire.RenderedStream)
    assert after == before
    assert all(len(reply) > 200_000 and reply.endswith(b"0\r\n\r\n") for reply in after)
