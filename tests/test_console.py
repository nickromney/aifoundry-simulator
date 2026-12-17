"""The operator console is four static files the simulator serves itself."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

CONSOLE = Path(__file__).resolve().parents[1] / "app" / "console"
FILES = {
    "index.html": "text/html",
    "console.css": "text/css",
    "console.js": "text/javascript",
    "icon.svg": "image/svg+xml",
}


@pytest.mark.contract("FDY-CONSOLE")
def test_the_console_is_served_from_local_files(client):
    assert sorted(path.name for path in CONSOLE.iterdir()) == sorted(FILES)
    index = client.get("/foundry/console/")
    assert index.status_code == 200
    assert index.text == (CONSOLE / "index.html").read_text()
    for name, media_type in FILES.items():
        served = client.get(f"/foundry/console/{name}")
        assert served.status_code == 200, name
        assert served.headers["content-type"].startswith(media_type), name
        assert served.text == (CONSOLE / name).read_text()
        # Rechecked on every load, so a restarted simulator never shows an old page.
        assert served.headers["cache-control"] == "no-cache", name
    # Anonymous, like the health probe: the page holds nothing until a key is typed into it.
    assert client.get("/foundry/console/missing.js").status_code == 404
    assert client.get("/").json()["entrypoints"]["console"] == "/foundry/console/"


@pytest.mark.contract("FDY-CONSOLE")
def test_the_console_loads_nothing_from_elsewhere_and_holds_no_key():
    """It must work offline and under a strict Content-Security-Policy, and ship no credential."""
    html = (CONSOLE / "index.html").read_text()
    css = (CONSOLE / "console.css").read_text()
    script = (CONSOLE / "console.js").read_text()

    assert re.findall(r"<script\b[^>]*>", html) == ['<script src="console.js" defer>']
    assert re.findall(r'<link\b[^>]*rel="stylesheet"[^>]*>', html) == ['<link rel="stylesheet" href="console.css">']
    assert "<style" not in html and not re.search(r"\sstyle=", html)
    assert not re.search(r"\son[a-z]+=", html), "inline event handlers"
    for name, text in (("index.html", html), ("console.css", css)):
        assert not re.search(r"""(?:src|href|url\()\s*=?\s*["']?(?:https?:)?//""", text), name
    assert "@import" not in css
    # Data from the API is never parsed as HTML, and nothing is evaluated.
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert banned not in script, banned
    # The admin key lives in sessionStorage for the tab only.
    assert "localStorage" not in script
    for text in (html, css, script):
        assert "local-foundry-admin-key" not in text


@pytest.mark.contract("FDY-CONSOLE")
def test_the_create_form_starts_from_the_defaults_the_api_would_fill_in():
    script = (CONSOLE / "console.js").read_text()
    block = re.search(r"const NEW_DEPLOYMENT = \{(.*?)\};", script, re.S)
    assert block
    written = {
        name: json.loads(value.replace("'", '"')) for name, value in re.findall(r"(\w+): ('[^']*'|[^,\s]+),", block[1])
    }
    contract = json.loads((CONSOLE.parents[1] / "contracts" / "management_resources.json").read_text())
    fields = contract["deployment"]["fields"]
    assert written == {name: field["omitted"] for name, field in fields.items() if not field["required"]}
