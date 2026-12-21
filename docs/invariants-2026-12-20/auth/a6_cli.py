import sys, os, threading, io, json, contextlib, traceback

sys.path.insert(0, ".")
import tempfile

BAD = tempfile.gettempdir() + "/foundrysim-bad.bin"
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from app import cli

MODE = {"body": b"{}", "status": 200}


class S(BaseHTTPRequestHandler):
    def _a(self):
        n = int(self.headers.get("content-length") or 0)
        self.rfile.read(n)
        b = MODE["body"]
        self.send_response(MODE["status"])
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    do_GET = do_POST = do_PUT = do_DELETE = _a

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), S)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"


def run(label, argv, body=b"{}", status=200, stdin=""):
    MODE.update(body=body, status=status)
    out, err = io.StringIO(), io.StringIO()
    old = sys.stdin
    sys.stdin = io.StringIO(stdin)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        res = f"exit {code}"
    except SystemExit as e:
        res = f"SystemExit({e.code})"
    except BaseException as e:
        res = f"UNCAUGHT {type(e).__name__}: {str(e)[:90]}"
    finally:
        sys.stdin = old
    print(f"{label:58s} -> {res} | out={out.getvalue()[:40]!r} err={err.getvalue()[:60]!r}")


B = ["--base-url", base]
run("status 200 json", B + ["status"])
run("status 401", B + ["status"], status=401)
run("status 200 non-json body", B + ["status"], body=b"<html>")
run("status 204 empty body", B + ["cache-flush"], body=b"", status=204)
run("status 302", B + ["status"], status=302)
run("status 200 body NaN", B + ["status"], body=b"NaN")
run("status 200 deep json", B + ["status"], body=b"[" * 200000)
run("status 200 5000-digit int", B + ["status"], body=b"9" * 5000)
run("embed 200 non-json", B + ["embed", "x"], body=b"<html>")
run("embed 200 json without data", B + ["embed", "x"], body=b"{}")
run("embed 200 data empty", B + ["embed", "x"], body=b'{"data":[]}')
run("embed 200 embedding of strings", B + ["embed", "x"], body=b'{"model":"m","usage":{},"data":[{"embedding":["a"]}]}')
run("embed 200 body is list", B + ["embed", "x"], body=b"[]")
run("inspect deep json", B + ["inspect"], body=b"[" * 200000)
run("inspect all 200", B + ["inspect"])
run("faults-set missing file", B + ["faults-set", "/nonexistent/x.json"])
run("faults-set directory", B + ["faults-set", "/tmp"])
run("faults-set stdin", B + ["faults-set", "-"], stdin="{}")
open(BAD, "wb").write(b"\xff\xfe{}")
run("faults-set non-utf8 file", B + ["faults-set", BAD])
run("no command", B)
run("unknown command", B + ["nope"])
run("connection refused", ["--base-url", "http://127.0.0.1:9", "status"])
run("base-url malformed ipv6", ["--base-url", "http://[::1", "status"])
run("inspect base-url malformed ipv6", ["--base-url", "http://[::1", "inspect"])
run("base-url ftp", ["--base-url", "ftp://x", "status"])
run("base-url empty", ["--base-url", "", "status"])
run("api-key non-latin1", B + ["--api-key", "ключ", "models"])
run("admin-key newline", B + ["--admin-key", "a\nb", "status"])
run("chat deployment with space", B + ["chat", "hi", "--deployment", "a b"])
run("chat deployment with '#'", B + ["chat", "hi", "--deployment", "a#b"])
run("chat prompt lone surrogate", B + ["chat", "\ud800"])
run("analyze bad output-type", B + ["analyze", "x", "--output-type", "Nope"])
