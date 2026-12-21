"""app.http_client against a real local server: what it sends, and what it refuses to do."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import app.cli as cli
from app import http_client


class _Handler(BaseHTTPRequestHandler):
    def _answer(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        seen = {
            "method": self.command,
            "path": self.path,
            "body": self.rfile.read(length).decode(),
            "content_type": self.headers.get("content-type"),
            "admin_key": self.headers.get("x-foundry-admin-key"),
        }
        status = 302 if self.path.startswith("/moved") else 404 if self.path.startswith("/missing") else 200
        body = json.dumps(seen).encode()
        self.send_response(status)
        if status == 302:
            self.send_header("location", "/elsewhere")
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = _answer

    def log_message(self, format: str, *args: object) -> None:
        return None


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_send_returns_the_status_headers_and_body(server):
    response = http_client.send("GET", f"{server}/ok", timeout=5)
    assert (response.status_code, response.is_success) == (200, True)
    assert response.headers["Content-Type"] == "application/json"
    assert response.json()["path"] == "/ok"


def test_an_error_status_is_a_response_not_an_exception(server):
    response = http_client.send("GET", f"{server}/missing", timeout=5)
    assert (response.status_code, response.is_success) == (404, False)
    assert response.json()["path"] == "/missing"


def test_a_redirect_is_returned_and_not_followed(server):
    response = http_client.send("GET", f"{server}/moved", timeout=5)
    assert (response.status_code, response.is_success) == (302, False)
    assert response.headers["location"] == "/elsewhere"
    assert response.json()["path"] == "/moved"


@pytest.mark.parametrize("url", ["file:///etc/hosts", "ftp://127.0.0.1/x", "localhost:8020/x", ""])
def test_only_http_and_https_urls_are_sent(url):
    with pytest.raises(http_client.TransportError, match="only http and https"):
        http_client.send("GET", url, timeout=5)


def test_no_listener_is_a_transport_error():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    httpd.server_close()
    with pytest.raises(http_client.TransportError):
        http_client.send("GET", f"http://127.0.0.1:{port}/", timeout=5)


def test_body_text_survives_bytes_that_are_not_utf8():
    response = http_client.HttpResponse(200, http_client.Message(), b"caf\xe9")
    assert response.text == "caf�"
    with pytest.raises(json.JSONDecodeError):
        http_client.HttpResponse(200, http_client.Message(), b"not json").json()


@pytest.mark.contract("CLI-CLIENT")
def test_cli_client_sends_method_query_headers_and_json(server, capsys):
    """The CLI's own client, which the other CLI tests replace with TestClient."""
    assert cli.main(["--base-url", f"{server}/", "--admin-key", "k", "cache-flush"]) == 0
    flushed = json.loads(capsys.readouterr().out)
    assert (flushed["method"], flushed["path"], flushed["admin_key"]) == (
        "DELETE",
        "/foundry/management/semantic-cache",
        "k",
    )

    assert cli.main(["--base-url", server, "--api-version", "v 1", "chat", "hi"]) == 0
    chat = json.loads(capsys.readouterr().out)
    assert chat["method"] == "POST"
    assert chat["path"].endswith("/chat/completions?api-version=v+1")
    assert chat["content_type"] == "application/json"
    assert json.loads(chat["body"]) == {"messages": [{"role": "user", "content": "hi"}]}

    assert cli.main(["--base-url", server, "reset"]) == 0
    reset = json.loads(capsys.readouterr().out)
    assert (reset["method"], reset["body"]) == ("POST", "")


@pytest.mark.contract("CLI-CLIENT")
def test_cli_reports_a_transport_failure_and_exits_1(capsys):
    assert cli.main(["--base-url", "file:///tmp", "status"]) == 1
    assert capsys.readouterr().err == "request failed: only http and https URLs are supported\n"


@pytest.mark.parametrize("url", ["http://[::1", "http://[not-an-address]/x", "http://127.0.0.1:port/x"])
def test_a_url_that_cannot_be_read_is_a_transport_error(url):
    # ``urlsplit`` raised its own ValueError before the request was tried.
    with pytest.raises(http_client.TransportError):
        http_client.send("GET", url, timeout=5)


@pytest.mark.contract("CLI-CLIENT")
def test_cli_reports_a_rules_file_it_cannot_read_and_exits_1(tmp_path, capsys):
    missing = tmp_path / "no-such-rules.json"
    assert cli.main(["faults-set", str(missing)]) == 1
    assert capsys.readouterr().err.startswith(f"cannot read {missing}: ")
    binary = tmp_path / "rules.bin"
    binary.write_bytes(b"\xff\xfe\x00")
    assert cli.main(["faults-set", str(binary)]) == 1
    assert capsys.readouterr().err.startswith(f"cannot read {binary}: ")


@pytest.mark.contract("CLI-CLIENT")
def test_cli_embed_shows_an_answer_that_is_not_an_embedding_and_exits_1(server, capsys):
    # A 200 from something that is not the simulator: shown as it came, not a traceback.
    assert cli.main(["--base-url", server, "embed", "some text"]) == 1
    shown = capsys.readouterr()
    assert json.loads(shown.out)["method"] == "POST"
    assert shown.err == "the answer is not an embeddings response\n"


def test_the_timeout_bounds_the_whole_request_and_not_each_read():
    # It was the wait for each piece: a server sending a byte at a time, each inside it, was read to the end.
    import socket
    import time

    listener = socket.create_server(("127.0.0.1", 0))

    def drip() -> None:
        connection, _ = listener.accept()
        with connection:
            connection.recv(65536)
            connection.sendall(b"HTTP/1.1 200 OK\r\ncontent-length: 40\r\n\r\n")
            try:
                for _ in range(40):
                    connection.sendall(b"x")
                    time.sleep(0.1)
            except OSError:
                pass

    threading.Thread(target=drip, daemon=True).start()
    started = time.perf_counter()
    with pytest.raises(http_client.TransportError, match="timed out"):
        http_client.send("GET", f"http://127.0.0.1:{listener.getsockname()[1]}/", timeout=0.5)
    assert time.perf_counter() - started < 1.5
    listener.close()


def test_a_worker_that_fails_is_the_transport_error_it_was(server):
    assert http_client.send("GET", f"{server}/x", timeout=5).status_code == 200
    with pytest.raises(http_client.TransportError, match="only http and https"):
        http_client.send("GET", "file:///etc/hosts", timeout=5)
