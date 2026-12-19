"""Call the app as a raw ASGI callable: no httpx, no sockets. Used by benchmark_requests.py."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

KEY = b"local-foundry-key-alpha"
ADMIN = b"local-foundry-admin-key"


def setup_tree(app_root: Path) -> None:
    app_root = app_root.resolve()
    os.chdir(app_root)
    os.environ["FOUNDRY_LATENCY_MS"] = "0"
    os.environ["AIFOUNDRY_CONFIG_PATH"] = "examples/foundry.json"
    sys.path.insert(0, str(app_root))
    import app

    f = Path(app.__file__).resolve()
    assert app_root in f.parents, f"app imported from {f}, not under {app_root}"


class Req:
    __slots__ = ("method", "path", "query", "headers", "body", "expect", "stream_marker")

    def __init__(
        self, method, target, body=None, *, key=KEY, admin=False, expect=200, stream_marker=None, headers=None
    ):
        self.method = method
        path, _, query = target.partition("?")
        self.path = path
        self.query = query.encode()
        hs = []
        if admin:
            hs.append((b"x-foundry-admin-key", ADMIN))
        elif key is not None:
            hs.append((b"api-key", key))
        hs.append((b"host", b"test"))
        hs.append((b"accept", b"*/*"))
        if body is not None:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            hs.append((b"content-type", b"application/json"))
            hs.append((b"content-length", str(len(body)).encode()))
        self.body = body or b""
        self.headers = hs + (headers or [])
        self.expect = expect
        self.stream_marker = stream_marker


class Result:
    __slots__ = ("status", "headers", "body")


async def call(app, req: Req) -> Result:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": req.method,
        "scheme": "http",
        "path": req.path,
        "raw_path": req.path.encode(),
        "query_string": req.query,
        "root_path": "",
        "headers": req.headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8000),
        "state": {},
    }
    sent = False
    never = None

    async def receive():
        nonlocal sent, never
        if not sent:
            sent = True
            return {"type": "http.request", "body": req.body, "more_body": False}
        if never is None:
            never = asyncio.get_running_loop().create_future()
        await never  # a live connection stays open; cancelled by the app when done
        return {"type": "http.disconnect"}

    res = Result()
    res.status = None
    res.headers = []
    chunks = []

    async def send(message):
        if message["type"] == "http.response.start":
            res.status = message["status"]
            res.headers = message.get("headers", [])
        elif message["type"] == "http.response.body":
            b = message.get("body", b"")
            if b:
                chunks.append(b)

    await app(scope, receive, send)
    res.body = b"".join(chunks)
    return res


def check(res: Result, req: Req) -> None:
    assert res.status == req.expect, (req.method, req.path, res.status, res.body[:300])
    if req.stream_marker is not None:
        assert req.stream_marker in res.body, (req.path, "stream did not finish", res.body[-300:])
