"""The generation guard in conftest.py fails a request that skips ``generate``."""

from __future__ import annotations

import pytest

from app import engine
from tests import conftest
from tests.conftest import API_HEADERS, CHAT_PATH, chat_body


@pytest.fixture
def defined_in(tmp_path, monkeypatch):
    """Run source as if it lived in app/<file>: a stand-in app directory, so its frames count as app code."""
    monkeypatch.setattr(conftest, "APP_DIR", str(tmp_path / "app"))

    def _defined_in(app_file: str, source: str) -> dict:
        namespace: dict = {"engine": engine}
        exec(compile(source, str(tmp_path / "app" / app_file), "exec"), namespace)
        return namespace

    return _defined_in


BYPASS = (
    "def route():\n    return engine.chat_completion_payload(model='m', messages=[], max_tokens=None)\n"
    "def touches_cache(cache):\n    return cache.lookup('d', [0.0], score_threshold=0.1, ttl_seconds=1)\n"
)


def test_app_code_that_calls_the_engine_directly_fails(_generation_steps_run_inside_generate, defined_in):
    with pytest.raises(AssertionError, match="outside app.generation.generate"):
        defined_in("routes/planted.py", BYPASS)["route"]()
    _generation_steps_run_inside_generate.clear()  # reported above; do not fail this test at teardown


def test_app_code_that_builds_its_own_completion_fails(_generation_steps_run_inside_generate, defined_in):
    source = "def route():\n    return {'content': engine.completion_text([], 'm', None)}\n"
    with pytest.raises(AssertionError, match=r"completion_text was called from planted.py"):
        defined_in("routes/planted.py", source)["route"]()
    _generation_steps_run_inside_generate.clear()


def test_a_swallowed_violation_still_fails_the_test(_generation_steps_run_inside_generate, defined_in):
    source = (
        "def route():\n    try:\n        return engine.responses_payload(model='m', messages=[], max_output_tokens=None)\n"
        "    except Exception:\n        return None\n"
    )
    assert defined_in("routes/planted.py", source)["route"]() is None
    assert len(_generation_steps_run_inside_generate) == 1, "teardown would fail this test"
    _generation_steps_run_inside_generate.clear()


def test_app_code_that_reads_the_cache_directly_fails(client, _generation_steps_run_inside_generate, defined_in):
    cache = client.app.state.foundry.semantic_cache
    with pytest.raises(AssertionError, match=r"SemanticCache.lookup was called from planted.py:\d+ touches_cache"):
        defined_in("routes/planted.py", BYPASS)["touches_cache"](cache)
    _generation_steps_run_inside_generate.clear()


def test_the_same_call_under_generate_passes(defined_in):
    source = "def generate():\n    return engine.chat_completion_payload(model='m', messages=[], max_tokens=None)\n"
    assert defined_in("generation.py", source)["generate"]()["object"] == "chat.completion"


def test_tests_may_call_the_steps_directly():
    assert engine.responses_payload(model="m", messages=[], max_output_tokens=None)["object"] == "response"


def test_a_real_request_passes_the_guard(client):
    assert client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello")).status_code == 200
