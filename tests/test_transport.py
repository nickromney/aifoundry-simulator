"""The server transport the measurements in docs/FOUNDRY-PERFORMANCE.md rely on.

The image starts uvicorn without ``--http`` or ``--loop``, so uvicorn picks
httptools and uvloop only when both import. Dropping either dependency would
fall back to the pure-Python transport silently, at about twice the latency.
"""

from __future__ import annotations

import sys

import pytest
from uvicorn.config import Config


def test_uvicorn_auto_selects_httptools():
    config = Config("app.main:app")
    config.load()
    assert config.http_protocol_class.__module__ == "uvicorn.protocols.http.httptools_impl"


@pytest.mark.skipif(sys.platform == "win32", reason="uvloop does not support Windows")
def test_uvicorn_auto_selects_uvloop():
    import uvloop

    loop_factory = Config("app.main:app").get_loop_factory()
    assert loop_factory is not None
    loop = loop_factory()
    try:
        assert isinstance(loop, uvloop.Loop)
    finally:
        loop.close()
