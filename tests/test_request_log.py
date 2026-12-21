"""The request log: what each inference request leaves behind, and its management routes."""

from __future__ import annotations

import dataclasses

import pytest

from app.request_log import FIELDS, OUTCOMES, RequestLog, RequestRecord, outcome_for
from tests.conftest import ADMIN_HEADERS, API_HEADERS, CHAT_PATH, EMBEDDINGS_PATH, base_config, chat_body

REQUESTS = "/foundry/management/requests"
FAULTS = "/foundry/management/faults"


def _log(capacity=1000):
    log = RequestLog(capacity)
    log.clock = lambda: 1700000000.5
    return log


def _add(log, deployment="d", outcome="ok", status=200, duration_ms=1.0, tokens=0, cache=None, stream=False):
    return log.record(
        deployment=deployment,
        operation="chat.completions",
        status=status,
        outcome=outcome,
        duration_ms=duration_ms,
        total_tokens=tokens,
        cache=cache,
        stream=stream,
    )


@pytest.mark.parametrize(
    ("status", "blocked", "injected", "expected"),
    [
        (200, False, False, "ok"),
        (399, False, False, "ok"),
        (400, False, False, "error"),
        (400, True, False, "content_filter"),
        (429, False, False, "rate_limited"),
        (500, False, False, "error"),
        (404, False, False, "error"),
        # A fault rule's answer is a fault whatever it looks like.
        (429, False, True, "fault"),
        (200, False, True, "fault"),
        (400, True, True, "fault"),
    ],
)
def test_outcome_for(status, blocked, injected, expected):
    assert outcome_for(status, blocked=blocked, injected=injected) == expected
    assert expected in OUTCOMES


def test_a_record_carries_what_was_given_and_a_running_sequence():
    log = _log()
    first = _add(log, duration_ms=1.23456, tokens=7, cache="miss", stream=True)
    second = _add(log, deployment="other", outcome="error", status=500)
    assert (first.sequence, second.sequence) == (1, 2)
    assert log.recent() == [
        {
            "sequence": 2,
            "at": 1700000000.5,
            "deployment": "other",
            "operation": "chat.completions",
            "status": 500,
            "outcome": "error",
            "duration_ms": 1.0,
            "total_tokens": 0,
            "cache": None,
            "stream": False,
        },
        {
            "sequence": 1,
            "at": 1700000000.5,
            "deployment": "d",
            "operation": "chat.completions",
            "status": 200,
            "outcome": "ok",
            "duration_ms": 1.235,
            "total_tokens": 7,
            "cache": "miss",
            "stream": True,
        },
    ]


def test_recent_is_newest_first_limited_and_filtered():
    log = _log()
    for index in range(6):
        _add(log, deployment="even" if index % 2 == 0 else "odd")
    assert [row["sequence"] for row in log.recent()] == [6, 5, 4, 3, 2, 1]
    assert [row["sequence"] for row in log.recent(limit=2)] == [6, 5]
    assert [row["sequence"] for row in log.recent(limit=1)] == [6]
    assert [row["sequence"] for row in log.recent(deployment="even")] == [5, 3, 1]
    assert [row["sequence"] for row in log.recent(limit=2, deployment="odd")] == [6, 4]
    assert log.recent(deployment="missing") == []


def test_the_log_keeps_only_the_newest_records_and_counts_them_all():
    log = _log(capacity=3)
    for _ in range(5):
        _add(log)
    snapshot = log.snapshot()
    assert (snapshot["capacity"], snapshot["recorded"], snapshot["held"]) == (3, 5, 3)
    assert [row["sequence"] for row in snapshot["requests"]] == [5, 4, 3]
    assert snapshot["summary"]["d"]["requests"] == 3
    assert log.clear() == 3
    assert log.clear() == 0
    assert log.snapshot() == {"capacity": 3, "recorded": 5, "held": 0, "summary": {}, "requests": []}
    assert _add(log).sequence == 6  # the sequence keeps counting after a clear


def test_snapshot_passes_its_limit_and_deployment_to_the_list_only():
    log = _log()
    _add(log, deployment="a")
    _add(log, deployment="b")
    _add(log, deployment="b")
    snapshot = log.snapshot(limit=1, deployment="b")
    assert [row["sequence"] for row in snapshot["requests"]] == [3]
    assert list(snapshot["summary"]) == ["a", "b"]
    assert RequestLog().capacity == 1000
    assert len(log.snapshot()["requests"]) == 3


def test_summary_totals_each_deployment():
    log = _log()
    for duration in range(1, 21):  # 1..20 ms
        _add(log, deployment="zeta", duration_ms=float(duration), tokens=10, cache="hit" if duration <= 5 else "miss")
    _add(log, deployment="alpha", outcome="content_filter", status=400, duration_ms=2.0)
    _add(log, deployment="alpha", outcome="rate_limited", status=429, duration_ms=4.0)
    _add(log, deployment="alpha", outcome="fault", status=500, duration_ms=6.0)
    _add(log, deployment="alpha", outcome="error", status=404, duration_ms=8.0, tokens=3)
    summary = log.summary()
    assert list(summary) == ["alpha", "zeta"]
    assert summary["zeta"] == {
        "requests": 20,
        "outcomes": {"ok": 20, "content_filter": 0, "rate_limited": 0, "fault": 0, "error": 0},
        "total_tokens": 200,
        "cache_hits": 5,
        "cache_misses": 15,
        "duration_ms": {"p50": 10.0, "p95": 19.0, "max": 20.0},
    }
    assert summary["alpha"] == {
        "requests": 4,
        "outcomes": {"ok": 0, "content_filter": 1, "rate_limited": 1, "fault": 1, "error": 1},
        "total_tokens": 3,
        "cache_hits": 0,
        "cache_misses": 0,
        "duration_ms": {"p50": 4.0, "p95": 8.0, "max": 8.0},
    }
    one = _log()
    _add(one, duration_ms=7.0)
    assert one.summary()["d"]["duration_ms"] == {"p50": 7.0, "p95": 7.0, "max": 7.0}


@pytest.mark.contract("MGMT-REQUEST-LOG")
def test_every_inference_request_is_logged_with_its_outcome(make_client):
    document = base_config()
    document["deployments"].append({"name": "limited", "model": "gpt-4o", "requests_per_minute": 1})
    client = make_client(document)
    client.app.state.foundry.rate_limits.clock = lambda: 1000.0

    assert (
        client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("What is the capital of France?")).status_code == 200
    )
    assert (
        client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("What is the capital of France?")).status_code == 200
    )
    assert client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("bad [simulate:violence=6]")).status_code == 400
    assert (
        client.post(CHAT_PATH, headers=API_HEADERS, json={**chat_body("stream it"), "stream": True}).status_code == 200
    )
    assert client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "hello"}).status_code == 200
    v1 = {"model": "limited", "input": "hello"}
    assert client.post("/openai/v1/responses", headers=API_HEADERS, json=v1).status_code == 200
    assert client.post("/openai/v1/responses", headers=API_HEADERS, json=v1).status_code == 429
    rules = {"rules": [{"name": "boom", "deployment": "limited", "fault": {"type": "server_error"}}]}
    assert client.put(FAULTS, headers=ADMIN_HEADERS, json=rules).status_code == 200
    assert client.post("/openai/v1/responses", headers=API_HEADERS, json=v1).status_code == 500
    # Requests that never reach a runner are not inference requests: no key, no such deployment.
    assert client.post(CHAT_PATH, json=chat_body("no key")).status_code == 401
    missing = "/openai/deployments/nope/chat/completions?api-version=2024-10-21"
    assert client.post(missing, headers=API_HEADERS, json=chat_body("x")).status_code == 404

    snapshot = client.get(REQUESTS, headers=ADMIN_HEADERS).json()
    assert (snapshot["capacity"], snapshot["recorded"], snapshot["held"]) == (1000, 8, 8)
    rows = snapshot["requests"][::-1]  # oldest first
    assert [
        (row["deployment"], row["operation"], row["status"], row["outcome"], row["cache"], row["stream"])
        for row in rows
    ] == [
        ("gpt-demo", "chat.completions", 200, "ok", "miss", False),
        ("gpt-demo", "chat.completions", 200, "ok", "hit", False),
        ("gpt-demo", "chat.completions", 400, "content_filter", None, False),
        ("gpt-demo", "chat.completions", 200, "ok", "miss", True),
        ("text-embedding-demo", "embeddings", 200, "ok", None, False),
        ("limited", "responses", 200, "ok", None, False),
        ("limited", "responses", 429, "rate_limited", None, False),
        ("limited", "responses", 500, "fault", None, False),
    ]
    # A cache hit and a refused request cost no tokens; an answer costs what it reports.
    assert [row["total_tokens"] > 0 for row in rows] == [True, False, False, True, True, True, False, False]
    assert all(row["duration_ms"] >= 0 and row["at"] > 0 for row in rows)
    assert [row["sequence"] for row in rows] == list(range(1, 9))
    assert snapshot["summary"]["gpt-demo"]["outcomes"] == {
        "ok": 3,
        "content_filter": 1,
        "rate_limited": 0,
        "fault": 0,
        "error": 0,
    }
    assert (snapshot["summary"]["gpt-demo"]["cache_hits"], snapshot["summary"]["gpt-demo"]["cache_misses"]) == (1, 2)
    # Nothing a caller sent or received is kept.
    assert "capital of France" not in client.get(REQUESTS, headers=ADMIN_HEADERS).text


@pytest.mark.contract("MGMT-REQUEST-LOG")
def test_request_log_routes_filter_clear_and_need_the_admin_key(client):
    for _ in range(3):
        client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello"))
    client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "hello"})

    assert client.get(REQUESTS).status_code == 401
    assert client.delete(REQUESTS).status_code == 401
    assert len(client.get(f"{REQUESTS}?limit=2", headers=ADMIN_HEADERS).json()["requests"]) == 2
    only = client.get(f"{REQUESTS}?deployment=text-embedding-demo", headers=ADMIN_HEADERS).json()
    assert [row["deployment"] for row in only["requests"]] == ["text-embedding-demo"]
    assert set(only["summary"]) == {"text-embedding-demo", "gpt-demo"}
    for bad in ("0", "1001", "ten", "-1", "1.5"):
        refused = client.get(f"{REQUESTS}?limit={bad}", headers=ADMIN_HEADERS)
        assert refused.status_code == 422, bad
        assert refused.json()["error"]["code"] == "InvalidQuery"
    assert len(client.get(f"{REQUESTS}?limit=1000", headers=ADMIN_HEADERS).json()["requests"]) == 4

    assert client.delete(REQUESTS, headers=ADMIN_HEADERS).json() == {"cleared": True, "cleared_requests": 4}
    assert client.get(REQUESTS, headers=ADMIN_HEADERS).json()["held"] == 0
    # A reset starts a new log.
    client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hello"))
    assert client.post("/foundry/management/reset", headers=ADMIN_HEADERS).status_code == 200
    assert client.get(REQUESTS, headers=ADMIN_HEADERS).json()["recorded"] == 0


def test_defaults_are_a_hundred_rows_no_tokens_and_no_cache():
    log = _log()
    for _ in range(150):
        plain = log.record(deployment="d", operation="embeddings", status=200, outcome="ok", duration_ms=1.0)
    assert (plain.total_tokens, plain.cache, plain.stream) == (0, None, False)
    assert len(log.recent()) == 100
    assert len(log.snapshot()["requests"]) == 100
    assert log.snapshot()["held"] == 150


def test_recent_rows_are_flat_projections_of_the_approved_fields(monkeypatch):
    # The console and the management route show exactly these. A field added to the
    # record must be added here on purpose; a nested value would need its own copy.
    assert FIELDS == (
        "sequence",
        "at",
        "deployment",
        "operation",
        "status",
        "outcome",
        "duration_ms",
        "total_tokens",
        "cache",
        "stream",
    )
    assert tuple(field.name for field in dataclasses.fields(RequestRecord)) == FIELDS

    def no_recursion(*args, **kwargs):
        raise AssertionError("recent() must not convert records recursively")

    monkeypatch.setattr(dataclasses, "_asdict_inner", no_recursion)
    log = _log()
    _add(log, tokens=3, cache="hit", stream=True)
    first, second = log.recent(), log.recent()
    assert (
        first
        == second
        == [
            {
                "sequence": 1,
                "at": 1700000000.5,
                "deployment": "d",
                "operation": "chat.completions",
                "status": 200,
                "outcome": "ok",
                "duration_ms": 1.0,
                "total_tokens": 3,
                "cache": "hit",
                "stream": True,
            }
        ]
    )
    assert all(type(value) in (int, float, str, bool, type(None)) for value in first[0].values())
    first[0]["deployment"] = "changed by a reader"
    assert first[0] is not second[0] and log.recent()[0]["deployment"] == "d"


def test_a_request_whose_runner_fails_is_recorded_as_a_500(make_client, monkeypatch):
    # Nothing was written: the log showed one request fewer than the caller had sent.
    from starlette.testclient import TestClient

    from app.refusals import Operation
    from app.routes import inference

    async def broken(state, deployment, request, endpoint):
        raise RuntimeError("runner bug")

    client = TestClient(make_client().app, raise_server_exceptions=False)
    assert client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hi")).status_code == 200
    monkeypatch.setitem(inference._RUNNERS, Operation.CHAT, broken)
    assert client.post(CHAT_PATH, headers=API_HEADERS, json=chat_body("hi")).status_code == 500
    logged = client.get(REQUESTS, headers=ADMIN_HEADERS).json()
    assert logged["recorded"] == 2 and logged["summary"]["gpt-demo"]["outcomes"]["error"] == 1
    newest = max(logged["requests"], key=lambda record: record["sequence"])
    assert (newest["status"], newest["outcome"], newest["operation"]) == (500, "error", "chat.completions")
    assert (newest["deployment"], newest["total_tokens"], newest["cache"], newest["stream"]) == (
        "gpt-demo",
        0,
        None,
        False,
    )
