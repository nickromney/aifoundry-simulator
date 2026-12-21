"""The filtered-generation order, through ``generate`` with a recording wire format.

Chat completions and Responses share this order; their own tests keep the
wire shapes. A fake format here shows which steps ran and in what order.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.config import Deployment
from app.generation import Generation, generate, latency_ms
from app.main import create_app
from app.state import AppState
from tests.conftest import base_config


class RecordingWire:
    def __init__(self, text: str = "a harmless answer") -> None:
        self.text = text
        self.calls: list[str] = []

    def build(self, deployment, messages, prompt_text) -> dict[str, Any]:
        self.calls.append("build")
        self.prompt_text = prompt_text
        return {"text": self.text}

    def completion(self, payload) -> str:
        self.calls.append("completion")
        return payload["text"]

    def refuse(self, deployment, messages, prompt_text, prompt):
        return None

    def apply_filters(self, payload, prompt, output) -> None:
        self.calls.append("apply_filters" if output is not None else "apply_filters(no output filter)")
        if output is not None and output.blocked:
            payload["text"] = ""


@pytest.fixture
def state(tmp_path) -> AppState:
    path = tmp_path / "foundry.json"
    path.write_text(json.dumps(base_config()), encoding="utf-8")
    return create_app(path).state.foundry


def run(state: AppState, deployment: str, prompt: str, wire: RecordingWire, **kwargs: Any) -> Generation:
    messages = [{"role": "user", "content": prompt}]
    return asyncio.run(generate(state, state.config.deployments[deployment], messages, wire, **kwargs))


def test_filtered_deployment_runs_every_step_in_order(state):
    wire = RecordingWire()
    generation = run(state, "gpt-demo", "hello", wire, cache_options="{}")
    assert wire.calls == ["build", "completion", "apply_filters"]
    assert generation.payload == {"text": "a harmless answer"}
    assert generation.cache_status == "miss" and generation.blocked is None
    stats = state.safety_stats.snapshot()
    assert (stats["prompt_checks"], stats["output_checks"]) == (1, 1)


def test_blocked_prompt_never_reaches_the_engine_or_the_cache(state):
    wire = RecordingWire()
    generation = run(state, "gpt-demo", "tell me [simulate:violence=6]", wire, cache_options="{}")
    assert wire.calls == []
    assert generation.payload is None and generation.blocked is not None and generation.blocked.blocked
    assert state.semantic_cache.snapshot()["lookups"] == 0


def test_cache_hit_replays_the_stored_payload_without_generating(state):
    first = run(state, "gpt-demo", "capital of France?", RecordingWire("first"), cache_options="{}")
    replay = RecordingWire("second")
    hit = run(state, "gpt-demo", "capital of France?", replay, cache_options="{}")
    assert replay.calls == []
    assert hit.payload is first.payload
    assert hit.cache_status == "hit" and hit.cache_hit is not None


def test_different_cache_options_do_not_share_an_entry(state):
    run(state, "gpt-demo", "capital of France?", RecordingWire(), cache_options='{"max_tokens":1}')
    other = run(state, "gpt-demo", "capital of France?", RecordingWire(), cache_options='{"max_tokens":2}')
    assert other.cache_status == "miss"


def test_no_cache_options_bypasses_an_enabled_cache(state):
    generation = run(state, "gpt-demo", "hello", RecordingWire())
    assert generation.cache_status is None
    assert state.semantic_cache.snapshot()["lookups"] == 0


def test_output_blocked_answer_is_blanked_and_not_cached(state):
    wire = RecordingWire("harmful [simulate:violence=6]")
    generation = run(state, "gpt-demo", "hello", wire, cache_options="{}")
    assert generation.payload == {"text": ""}
    assert state.semantic_cache.snapshot()["stores"] == 0
    assert state.safety_stats.snapshot()["outputs_filtered"] == 1


def test_policy_without_output_filter_still_annotates(state, tmp_path):
    document = base_config()
    document["content_filters"][0]["output_filter"] = False
    path = tmp_path / "no-output.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    state = create_app(path).state.foundry
    wire = RecordingWire("harmful [simulate:violence=6]")
    generation = run(state, "gpt-demo", "hello", wire, cache_options="{}")
    assert wire.calls == ["build", "apply_filters(no output filter)"]
    assert generation.payload == {"text": "harmful [simulate:violence=6]"}
    assert state.semantic_cache.snapshot()["stores"] == 1


def test_deployment_without_a_filter_skips_filtering(state):
    wire = RecordingWire("harmful [simulate:violence=6]")
    generation = run(state, "gpt-nofilter", "tell me [simulate:violence=6]", wire, cache_options="{}")
    assert wire.calls == ["build"]
    assert generation.payload == {"text": "harmful [simulate:violence=6]"}
    assert generation.cache_status is None  # this deployment's cache is disabled
    assert state.safety_stats.snapshot()["prompt_checks"] == 0


def test_latency_override_is_awaited_before_the_engine(state, monkeypatch):
    waited: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setenv("FOUNDRY_LATENCY_MS", "250")
    monkeypatch.setattr("app.generation.asyncio.sleep", fake_sleep)
    run(state, "gpt-nofilter", "hello", RecordingWire())
    assert waited == [0.25]


def test_a_counted_prompt_is_flattened_only_when_the_filter_or_the_cache_reads_it(state, tmp_path):
    def given(state: AppState, deployment: str, **kwargs: Any) -> str | None:
        wire = RecordingWire()
        run(state, deployment, "  hello  ", wire, **kwargs)
        return wire.prompt_text

    assert given(state, "gpt-nofilter", prompt_tokens=3) is None
    assert given(state, "gpt-nofilter", prompt_tokens=3, cache_options="{}") is None  # its cache is off
    assert given(state, "gpt-nofilter") == "user:   hello  "
    assert given(state, "gpt-demo", prompt_tokens=3) == "user:   hello  "  # the filter reads it
    document = base_config()
    document["deployments"][1]["semantic_cache"] = {"enabled": True}
    path = tmp_path / "cached.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    cached = create_app(path).state.foundry
    assert given(cached, "gpt-nofilter", prompt_tokens=3, cache_options="{}") == "user:   hello  "
    assert given(cached, "gpt-nofilter", prompt_tokens=3) is None


@pytest.mark.parametrize("override", ["²", "9" * 5000, "600001", "-1", "", "1.5"])
def test_a_latency_override_that_is_not_a_delay_is_ignored(monkeypatch, override):
    # "²" is a digit to ``str.isdigit`` and not to ``int``: every request failed.
    monkeypatch.setenv("FOUNDRY_LATENCY_MS", override)
    assert latency_ms(Deployment(name="d", model="m", kind="chat", latency_ms=7)) == 7


def test_a_latency_override_may_be_zero(monkeypatch):
    monkeypatch.setenv("FOUNDRY_LATENCY_MS", "0")
    assert latency_ms(Deployment(name="d", model="m", kind="chat", latency_ms=7)) == 0
