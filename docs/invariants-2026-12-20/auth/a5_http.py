import sys, os, threading, time, socket, json

sys.path.insert(0, ".")
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from app import http_client

seen = []


class P(BaseHTTPRequestHandler):
    def do_GET(self):
        seen.append((self.command, self.path, self.headers.get("host")))
        b = b'{"keys":[]}'
        self.send_response(200)
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), P)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]


def attempt(label, url, **env):
    old = dict(os.environ)
    for k in (
        "http_proxy",
        "HTTP_PROXY",
        "https_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
        "no_proxy",
        "NO_PROXY",
    ):
        os.environ.pop(k, None)
    os.environ.update(env)
    seen.clear()
    try:
        r = http_client.send("GET", url, timeout=3)
        print(f"{label}: status {r.status_code}; local listener saw {seen}")
    except http_client.TransportError as e:
        print(f"{label}: TransportError {str(e)[:90]}; listener saw {seen}")
    except BaseException as e:
        print(f"{label}: UNCAUGHT {type(e).__name__}: {e}")
    os.environ.clear()
    os.environ.update(old)


attempt(
    "1 http_proxy set, URL host issuer.invalid",
    "http://issuer.invalid/jwks.json",
    http_proxy=f"http://127.0.0.1:{port}",
)
attempt("2 http_proxy=socks5://", "http://issuer.invalid/jwks.json", http_proxy="socks5://127.0.0.1:1")
attempt("3 http_proxy=ftp://", "http://issuer.invalid/jwks.json", http_proxy="ftp://127.0.0.1:1")
attempt("4 http_proxy bare host:port", "http://issuer.invalid/jwks.json", http_proxy=f"127.0.0.1:{port}")
for u in (
    "file:///etc/passwd",
    "ftp://x/y",
    "",
    "HTTP://127.0.0.1:%d/x" % port,
    " http://127.0.0.1:%d/x" % port,
    "http://",
    "http://[::1",
    "http://127.0.0.1:99999/",
    "http://127.0.0.1:%d/a b" % port,
    "http://127.0.0.1:%d/\r\nX: y" % port,
    "http:///x",
    "http://\udcff/",
):
    attempt(f"url {u!r}", u)
# header oddities
for h in ({"x": "a\nb"}, {"x": "é€"}, {"a b": "c"}, {"x": 5}):
    try:
        r = http_client.send("GET", f"http://127.0.0.1:{port}/", headers=h, timeout=3)
        print("hdr", h, r.status_code)
    except http_client.TransportError as e:
        print("hdr", h, "TransportError", str(e)[:60])
    except BaseException as e:
        print("hdr", h, "UNCAUGHT", type(e).__name__, e)
for m in ("GE T", "", "ГЕТ", None):
    try:
        r = http_client.send(m, f"http://127.0.0.1:{port}/", timeout=3)
        print("method", repr(m), r.status_code)
    except http_client.TransportError as e:
        print("method", repr(m), "TransportError", str(e)[:60])
    except BaseException as e:
        print("method", repr(m), "UNCAUGHT", type(e).__name__, e)


# slow drip: timeout is per socket operation
def drip():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    p = s.getsockname()[1]

    def run():
        c, _ = s.accept()
        c.recv(4096)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n")
        for ch in b"[1,2] ":
            time.sleep(0.7)
            c.sendall(bytes([ch]))
        c.close()

    threading.Thread(target=run, daemon=True).start()
    return p


p = drip()
t = time.time()
try:
    r = http_client.send("GET", f"http://127.0.0.1:{p}/", timeout=1.0)
    print(f"slow drip with timeout=1.0: returned {r.status_code} after {time.time() - t:.1f}s")
except Exception as e:
    print("slow drip:", type(e).__name__, e, f"{time.time() - t:.1f}s")
