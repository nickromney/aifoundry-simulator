"""Compile the standard-library modules the server loads, for the image.

The Dockerfile runs this once, as root, in the runtime stage, with the
runtime's own interpreter. It starts the server as the image's CMD does
(uvicorn, its default loop and http implementations, the default config),
fetches /foundry/health with the healthcheck's own code, stops the server, and
writes hash-checked bytecode for every standard-library module this process
then holds. The list is read from the running server, not kept by hand, so a
change to the app or its dependencies changes it on the next build. A module
loaded later, by a request this run did not make, compiles from source in
memory when it is first imported: slower, never wrong. The rest of the
standard library, about two thirds of it, ships without bytecode.

A server that does not answer fails the build.
"""

from __future__ import annotations

import py_compile
import socket
import sys
import sysconfig
import threading
import time
from pathlib import Path
from urllib.request import urlopen

import uvicorn

START_TIMEOUT_SECONDS = 30.0


def serve_once() -> None:
    # The uvicorn command puts its --app-dir, the working directory by default, first on the path.
    sys.path.insert(0, str(Path.cwd()))
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config("app.main:app", log_level="warning"))
    # uvicorn installs signal handlers only on the main thread, so this one is left alone.
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while True:
        try:
            # The HEALTHCHECK's request, so the modules it loads are compiled too.
            urlopen(f"http://127.0.0.1:{port}/foundry/health", timeout=2).close()
            break
        except OSError:
            if time.monotonic() > deadline or not thread.is_alive():
                raise SystemExit("the server did not answer /foundry/health") from None
            time.sleep(0.05)
    server.should_exit = True
    thread.join(timeout=START_TIMEOUT_SECONDS)


def stdlib_sources() -> list[Path]:
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    found = set()
    for module in list(sys.modules.values()):
        origin = getattr(getattr(module, "__spec__", None), "origin", None)
        if isinstance(origin, str) and origin.endswith(".py"):
            path = Path(origin).resolve()
            if path.is_relative_to(stdlib) and "site-packages" not in path.parts:
                found.add(path)
    return sorted(found)


def main() -> None:
    serve_once()
    sources = stdlib_sources()
    for source in sources:
        py_compile.compile(str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
    print(f"compiled {len(sources)} standard-library modules")


if __name__ == "__main__":
    main()
