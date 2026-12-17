"""Fixtures for the console's browser tests: a simulator on a free port and a page of real Chromium.

Run by ``make test-console``, which brings Playwright in. Without it (``make test``, mutation testing) nothing
here is collected.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
import uvicorn

from app.main import create_app
from tests.conftest import ADMIN_HEADERS, ADMIN_KEY, API_HEADERS, API_KEY, base_config

collect_ignore_glob = [] if importlib.util.find_spec("playwright") else ["test_*.py"]

REFRESH_MS = 5000  # the console's own auto-refresh period

# Playwright's "networkidle" is true for good once a page has loaded, so it cannot tell when a refresh is over. This
# counts the console's requests. One is over a task after its body is read: by then the code awaiting it has run, and
# any request it went on to make is counted. A streamed answer is not waited for.
COUNT_REQUESTS = """
(() => {
  const realFetch = window.fetch;
  let started = 0;
  let pending = 0;
  let waiting = [];
  const over = () => {
    const channel = new MessageChannel();
    channel.port1.onmessage = () => {
      channel.port1.close();
      pending -= 1;
      if (pending === 0) { waiting.forEach((done) => done()); waiting = []; }
    };
    channel.port2.postMessage(null);
  };
  window.fetch = async (...args) => {
    started += 1;
    pending += 1;
    let response;
    try { response = await realFetch(...args); } catch (error) { over(); throw error; }
    if ((response.headers.get('content-type') || '').startsWith('text/event-stream')) { over(); return response; }
    const read = response.text.bind(response);
    response.text = () => read().finally(over);
    return response;
  };
  window.consoleFetches = () => started;
  window.consoleSettled = () => new Promise((done) => { if (pending === 0) done(); else waiting.push(done); });
})();
"""


class Simulator:
    """The running simulator, reached over HTTP as an operator's other tools would."""

    def __init__(self, url: str) -> None:
        self.url = url
        self._http = httpx.Client(base_url=url, timeout=10)

    def manage(self, method: str, path: str, body: Any = None) -> Any:
        answer = self._http.request(method, f"/foundry/management{path}", headers=ADMIN_HEADERS, json=body)
        answer.raise_for_status()
        return answer.json() if answer.content else None

    def chat(self, prompt: str, model: str = "gpt-nofilter") -> None:
        body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
        self._http.post("/openai/v1/chat/completions", headers=API_HEADERS, json=body).raise_for_status()

    def blocklist_items(self, name: str) -> list[str]:
        path = f"/contentsafety/text/blocklists/{name}/blocklistItems?api-version=2024-09-01"
        answer = self._http.get(path, headers=API_HEADERS).raise_for_status()
        return [item["text"] for item in answer.json()["value"]]


@pytest.fixture(scope="session")
def _running(tmp_path_factory) -> Iterator[Simulator]:
    config = tmp_path_factory.mktemp("console") / "foundry.json"
    config.write_text(json.dumps(base_config()), encoding="utf-8")
    server = uvicorn.Server(uvicorn.Config(create_app(config), host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the simulator did not start"
        time.sleep(0.01)
    yield Simulator(f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}")
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def simulator(_running: Simulator) -> Simulator:
    _running.manage("POST", "/reset")
    return _running


@pytest.fixture(scope="session")
def _browser() -> Iterator[Any]:
    sync_api = importlib.import_module("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except sync_api.Error as error:
            pytest.exit(f"Chromium did not start. Install it with: make test-console-browser\n{error}", returncode=1)
        yield browser
        browser.close()


class Console:
    """One tab of the console. Its clock is held, so an auto-refresh happens when a test asks for it."""

    def __init__(self, page: Any, url: str) -> None:
        self.page = page
        self.url = f"{url}/foundry/console/"

    def open(self, route: str, ready: str) -> Any:
        self.page.goto(f"{self.url}#{route}")
        self.page.locator(ready).first.wait_for()
        self.settle()
        return self.page

    def settle(self) -> None:
        """Wait until every request has been answered and what the page did with the answers, more requests included."""
        self.page.evaluate("window.consoleSettled()")

    def auto_refresh(self) -> None:
        """Let one refresh period pass, and the refresh it starts finish."""
        before = self.page.evaluate("window.consoleFetches()")
        self.page.clock.run_for(REFRESH_MS)
        assert self.page.evaluate("window.consoleFetches()") > before, "no refresh started"
        self.settle()


@pytest.fixture
def open_console(_browser: Any, simulator: Simulator) -> Iterator[Callable[..., Console]]:
    """Open the console, signed in unless told otherwise. A script error on any page fails the test."""
    contexts = []
    errors: list[str] = []

    def opened(*, api_key: bool = True, width: int = 1280) -> Console:
        context = _browser.new_context(viewport={"width": width, "height": 800})
        contexts.append(context)
        keys = {"admin": ADMIN_KEY, **({"api": API_KEY} if api_key else {})}
        for kind, key in keys.items():
            context.add_init_script(f"sessionStorage.setItem('foundry-console.{kind}', {json.dumps(key)})")
        context.add_init_script(COUNT_REQUESTS)
        page = context.new_page()
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.clock.install()
        return Console(page, simulator.url)

    yield opened
    for context in contexts:
        context.close()
    assert not errors, f"console script errors: {errors}"
