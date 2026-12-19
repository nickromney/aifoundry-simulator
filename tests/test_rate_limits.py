from __future__ import annotations

from dataclasses import replace

import pytest

from app.config import ConfigError, SemanticCacheSettings, parse_deployment
from app.rate_limits import Admission, RateLimiter
from tests.conftest import ADMIN_HEADERS, API_HEADERS, CHAT_PATH, EMBEDDINGS_PATH, base_config, chat, chat_body

LIMITS = "/foundry/management/rate-limits"
FAULTS = "/foundry/management/faults"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def limited_client(make_client, *, chat: dict | None = None, embeddings: dict | None = None):
    """A client whose gpt-demo / text-embedding-demo deployments carry limits, on a clock the test moves."""
    document = base_config()
    document["deployments"][0].update(chat or {})
    document["deployments"][0]["semantic_cache"] = {"enabled": False}
    document["deployments"][2].update(embeddings or {})
    client = make_client(document)
    clock = Clock()
    client.app.state.foundry.rate_limits.clock = clock
    return client, clock


@pytest.mark.contract("RATE-LIMIT-REQUESTS")
def test_requests_per_minute_refuses_the_request_after_the_limit(make_client):
    client, clock = limited_client(make_client, chat={"requests_per_minute": 2})

    first, second, third = chat(client), chat(client), chat(client)
    assert [first.status_code, second.status_code, third.status_code] == [200, 200, 429]
    assert first.headers["x-ratelimit-limit-requests"] == "2"
    assert first.headers["x-ratelimit-remaining-requests"] == "1"
    assert second.headers["x-ratelimit-remaining-requests"] == "0"
    assert "x-ratelimit-limit-tokens" not in first.headers
    # Seconds until every request is given back, one each 30 seconds; only for the limit that is set.
    assert (first.headers["x-ratelimit-reset-requests"], second.headers["x-ratelimit-reset-requests"]) == ("30", "60")
    assert "x-ratelimit-reset-tokens" not in first.headers

    # Both are owed in full, so any part given back is enough. The refused request is not counted, as live.
    assert third.headers["retry-after"] == "1"
    assert third.headers["x-ratelimit-reset-requests"] == "60"
    assert third.headers["retry-after-ms"] == "1000"
    assert "x-ms-error-code" not in third.headers
    assert third.headers["x-ratelimit-remaining-requests"] == "0"
    assert "x-foundry-injected-fault" not in third.headers
    error = third.json()["error"]
    assert (error["code"], error["type"]) == ("rate_limit_exceeded", "too_many_requests")
    assert "request rate limit" in error["message"]

    clock.now += 1
    assert chat(client).headers["x-ratelimit-remaining-requests"] == "-1"
    clock.now += 12.5
    waiting = chat(client)
    assert (waiting.status_code, waiting.headers["retry-after"]) == (429, "17")
    assert waiting.headers["x-ratelimit-reset-requests"] == "76"
    clock.now += 17
    assert chat(client).status_code == 200


@pytest.mark.contract("RATE-LIMIT-REQUESTS")
def test_refusals_and_recovery_are_the_recorded_ones():
    """Seconds, status, remaining, reset and Retry-After of a live deployment at 3 a minute, 15 December 2026."""
    recorded = [
        (0.0, None, 2, 20, None),
        (0.8, None, 1, 39, None),
        (1.6, None, 0, 58, None),
        (2.0, None, -1, 78, None),
        (2.453, "requests", -1, 77, 18),
        (7.224, "requests", -1, 72, 13),
        (15.505, "requests", 0, 64, 5),
        (23.5, None, -1, 76, None),
        (32.451, "requests", 0, 67, 8),
        (40.5, None, -1, 79, None),
        (49.349, "requests", -1, 70, 11),
        (57.697, "requests", 0, 62, 3),
    ]
    limiter, now, deployment = _limiter(requests_per_minute=3)
    for seconds, exceeded, remaining, reset, retry in recorded:
        now[0] = 1000.0 + seconds
        found = limiter.admit(deployment)
        assert (found.exceeded, found.remaining_requests, found.reset_requests_seconds) == (exceeded, remaining, reset)
        assert retry is None or found.retry_after_seconds == retry, seconds


@pytest.mark.contract("RATE-LIMIT-REQUESTS")
def test_requests_are_given_back_one_at_a_time(make_client):
    """Ten a minute is one every six seconds, not ten more when a minute is up."""
    client, clock = limited_client(make_client, chat={"requests_per_minute": 10})
    answers = [chat(client) for _ in range(10)]
    assert [answer.status_code for answer in answers] == [200] * 10
    assert [int(answer.headers["x-ratelimit-remaining-requests"]) for answer in answers] == [*range(9, -1, -1)]
    assert [answer.headers["x-ratelimit-reset-requests"] for answer in answers[::5]] == ["6", "36"]

    # A fifth of a second gives back enough for an eleventh, which leaves nearly a whole request too many owed.
    clock.now += 0.2
    extra, refused = chat(client), chat(client)
    assert [extra.status_code, refused.status_code] == [200, 429]
    for answer in (extra, refused):
        assert answer.headers["x-ratelimit-remaining-requests"] == "-1"
        assert answer.headers["x-ratelimit-reset-requests"] == "65"
    assert refused.headers["retry-after"] == "6"
    clock.now += 5.7
    assert chat(client).headers["retry-after"] == "1"
    clock.now += 0.2
    assert [chat(client).status_code, chat(client).status_code] == [200, 429]
    clock.now += 12
    assert [chat(client).status_code for _ in range(3)] == [200, 200, 429]
    # A refused request is not counted, however many there are: 66 seconds give all eleven back.
    clock.now += 66
    assert chat(client).headers["x-ratelimit-remaining-requests"] == "9"


@pytest.mark.contract("RATE-LIMIT-REQUESTS")
def test_the_window_reopens_after_sixty_seconds(make_client):
    client, clock = limited_client(make_client, chat={"requests_per_minute": 1})
    assert [chat(client).status_code, chat(client).status_code] == [200, 429]
    clock.now += 60
    reopened = chat(client)
    assert reopened.status_code == 200
    assert reopened.headers["x-ratelimit-remaining-requests"] == "0"
    # Straight after, one more gets in and then the wait is for that one.
    clock.now += 0.5
    assert chat(client).status_code == 200
    assert chat(client).headers["retry-after"] == "60"


@pytest.mark.contract("RATE-LIMIT-TOKENS")
def test_tokens_per_minute_charges_the_estimate_on_arrival_and_refuses_what_does_not_fit(make_client):
    client, _ = limited_client(make_client, chat={"tokens_per_minute": 60})
    prompt = "count these tokens please"  # 25 characters: 6 tokens, and 8 for being chat

    first = chat(client, prompt)
    assert first.status_code == 200
    assert first.headers["x-ratelimit-limit-tokens"] == "60"
    assert first.headers["x-ratelimit-remaining-tokens"] == "46"
    # The estimate is charged, not what the answer reports.
    assert first.json()["usage"]["total_tokens"] != 14
    assert "x-ratelimit-limit-requests" not in first.headers

    # Fourteen each: four fit in sixty, and the fifth is refused before it runs.
    answers = [chat(client, prompt) for _ in range(4)]
    assert [answer.status_code for answer in answers] == [200, 200, 200, 429]
    assert [answer.headers["x-ratelimit-remaining-tokens"] for answer in answers] == ["32", "18", "4", "0"]
    assert "token rate limit" in answers[-1].json()["error"]["message"]

    # The refusal took nothing: the four left still serve a request that needs four, and then none.
    def respond(text):
        return client.post("/openai/v1/responses", headers=API_HEADERS, json={"model": "gpt-demo", "input": text})

    fits = respond("nineteen characters")
    assert (fits.status_code, fits.headers["x-ratelimit-remaining-tokens"]) == (200, "0")
    assert respond("hi").status_code == 429


@pytest.mark.contract("RATE-LIMIT-TOKENS")
def test_streaming_answers_are_charged_and_carry_the_headers(make_client):
    client, _ = limited_client(make_client, chat={"tokens_per_minute": 10_000})
    streamed = chat(client, "stream this", stream=True)
    assert streamed.status_code == 200
    assert "data: [DONE]" in streamed.text
    assert int(streamed.headers["x-ratelimit-remaining-tokens"]) < 10_000


@pytest.mark.contract("RATE-LIMIT-TOKENS")
def test_embeddings_and_responses_are_charged(make_client):
    client, _ = limited_client(
        make_client, chat={"tokens_per_minute": 10_000}, embeddings={"tokens_per_minute": 3, "requests_per_minute": 5}
    )
    first = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "twelve chars"})
    assert first.status_code == 200
    assert first.headers["x-ratelimit-remaining-tokens"] == "0"
    # An answered embeddings request carries the token limit and what is left, as live did.
    assert {name for name in first.headers if name.startswith("x-ratelimit")} == {
        "x-ratelimit-limit-tokens",
        "x-ratelimit-remaining-tokens",
    }
    refused = client.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "more"})
    assert refused.status_code == 429
    assert {name for name in refused.headers if name.startswith("x-ratelimit")} == {
        "x-ratelimit-limit-tokens",
        "x-ratelimit-reset-tokens",
    }

    body = {
        "input": [
            {"role": "user", "content": "Return "},
            {"role": "user", "content": [{"type": "input_text", "text": "pong."}]},
        ],
        "model": "gpt-demo",
    }
    answered = client.post("/openai/v1/responses", headers=API_HEADERS, json={**body, "instructions": "Briefly."})
    assert answered.status_code == 200
    # Twenty characters of input and instructions: five tokens, whatever the answer then reports.
    assert answered.headers["x-ratelimit-remaining-tokens"] == "9995"
    assert answered.json()["usage"]["total_tokens"] > 5


def _walked_characters(value):
    """How the estimate read the turns before a request until contexts kept the count: every message, every time."""
    found, waiting = 0, [value]
    while waiting:
        value = waiting.pop()
        if isinstance(value, str):
            found += len(value)
        elif isinstance(value, list):
            waiting.extend(value)
        elif isinstance(value, dict):
            waiting.extend(value.get(field) for field in ("content", "text", "output"))
    return found


@pytest.mark.contract("RATE-LIMIT-TOKENS")
def test_every_turn_of_a_long_chain_or_conversation_is_charged_for_all_the_turns_before_it(make_client):
    client, _ = limited_client(make_client, chat={"tokens_per_minute": 10**9})
    state = client.app.state.foundry

    def used():
        return client.get(LIMITS, headers=ADMIN_HEADERS).json()["deployments"]["gpt-demo"]["tokens_used"]

    def asked(turn):
        if turn % 3 == 0:
            return f"turn {turn} " * (turn % 7 + 1)
        return [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": f"part {turn}"}, {"type": "input_text", "text": "!"}],
            },
            {"role": "assistant", "content": [{"type": "output_text", "text": "x" * turn}]},
        ]

    made = client.post("/api/projects/demo/openai/v1/conversations", headers=API_HEADERS, json={})
    previous, conversation = None, made.json()["id"]
    for turn in range(60):
        for continues in ("previous_response_id", "conversation"):
            body = {"model": "gpt-demo", "input": asked(turn)}
            if continues == "conversation":
                before = must(state.conversations.context(conversation))
                body["conversation"] = conversation
            elif previous is not None:
                before = must(state.responses.get(previous)).context
                body["previous_response_id"] = previous
            else:
                before = None
            earlier = 0 if before is None else _walked_characters(before.messages())
            spent = used()
            answered = client.post("/openai/v1/responses", headers=API_HEADERS, json=body)
            assert answered.status_code == 200, answered.text
            assert used() - spent == (_walked_characters(body["input"]) + earlier) // 4, (turn, continues)
            if continues == "previous_response_id":
                previous = answered.json()["id"]
    # The last turns were charged for a long history, not just their own input.
    assert earlier > 1_000


def must[T](value: T | None) -> T:
    assert value is not None
    return value


@pytest.mark.contract("RATE-LIMIT-TOKENS")
def test_a_semantic_cache_hit_counts_as_a_request_but_costs_no_tokens(make_client):
    document = base_config()
    document["deployments"][0].update({"tokens_per_minute": 10_000, "requests_per_minute": 10})
    client = make_client(document)

    miss = chat(client, "cache me")
    hit = chat(client, "cache me")
    assert (miss.headers["x-semantic-cache"], hit.headers["x-semantic-cache"]) == ("miss", "hit")
    assert hit.headers["x-ratelimit-remaining-tokens"] == miss.headers["x-ratelimit-remaining-tokens"]
    assert (miss.headers["x-ratelimit-remaining-requests"], hit.headers["x-ratelimit-remaining-requests"]) == ("9", "8")


@pytest.mark.contract("RATE-LIMIT-SCOPE")
def test_limits_are_per_deployment_and_unlimited_deployments_send_no_headers(make_client):
    client, _ = limited_client(make_client, chat={"requests_per_minute": 1})
    assert [chat(client).status_code, chat(client).status_code] == [200, 429]

    other = "/openai/deployments/gpt-nofilter/chat/completions?api-version=2024-10-21"
    for _ in range(3):
        response = client.post(other, headers=API_HEADERS, json=chat_body("hi"))
        assert response.status_code == 200
        assert not [name for name in response.headers if name.startswith("x-ratelimit")]


@pytest.mark.contract("RATE-LIMIT-SCOPE")
def test_rejected_and_refused_requests_are_not_counted(make_client):
    client, _ = limited_client(make_client, chat={"requests_per_minute": 2, "tokens_per_minute": 10_000})

    assert client.post(CHAT_PATH, json=chat_body("hi")).status_code == 401
    # A request the pipeline rejects was admitted, so it is a request, charged for what it sent.
    invalid = client.post(CHAT_PATH, headers=API_HEADERS, json={"messages": "nope"})
    assert invalid.status_code == 400
    # As live, its 400 does not say what it was charged.
    assert not [name for name in invalid.headers if name.startswith("x-ratelimit")]
    used = client.get(LIMITS, headers=ADMIN_HEADERS).json()["deployments"]["gpt-demo"]
    assert (used["requests_used"], used["tokens_used"]) == (1, 5)
    # A body that is not JSON, or not an object, is charged nothing.
    tokens_only, _ = limited_client(make_client, chat={"tokens_per_minute": 10_000})
    for raw in ("{", "[]"):
        unreadable = tokens_only.post(CHAT_PATH, headers=API_HEADERS, content=raw)
        used = tokens_only.get(LIMITS, headers=ADMIN_HEADERS).json()["deployments"]["gpt-demo"]
        assert (unreadable.status_code, used["tokens_used"]) == (400, 0)

    client.put(
        FAULTS,
        headers=ADMIN_HEADERS,
        json={"rules": [{"name": "down", "times": 3, "fault": {"type": "server_error"}}]},
    )
    assert [chat(client).status_code for _ in range(3)] == [500, 500, 500]
    assert chat(client).headers["x-ratelimit-remaining-requests"] == "0"
    assert chat(client).status_code == 429


@pytest.mark.contract("RATE-LIMIT-SCOPE")
def test_every_route_family_shares_the_deployment_window(make_client):
    client, _ = limited_client(make_client, chat={"requests_per_minute": 3})
    assert chat(client).status_code == 200
    assert (
        client.post(
            "/openai/v1/chat/completions", headers=API_HEADERS, json=chat_body("hi", model="gpt-demo")
        ).status_code
        == 200
    )
    models = "/models/chat/completions?api-version=2024-05-01-preview"
    assert client.post(models, headers=API_HEADERS, json=chat_body("hi", model="gpt-demo")).status_code == 200
    assert client.post(models, headers=API_HEADERS, json=chat_body("hi", model="gpt-demo")).status_code == 429


@pytest.mark.contract("RATE-LIMIT-MANAGEMENT")
def test_rate_limit_status_lists_limited_deployments(make_client):
    client, clock = limited_client(make_client, chat={"requests_per_minute": 5, "tokens_per_minute": 500})
    assert client.get(LIMITS).status_code == 401
    assert client.get(LIMITS, headers=ADMIN_HEADERS).json() == {
        "window_seconds": 60,
        "deployments": {
            "gpt-demo": {
                "tokens_per_minute": 500,
                "requests_per_minute": 5,
                "request_window_seconds": 60,
                "requests_per_window": 5,
                "tokens_used": 0,
                "requests_used": 0,
                "window_resets_in_seconds": None,
                "request_window_resets_in_seconds": None,
            }
        },
    }

    assert chat(client).status_code == 200
    used = 9  # "hello" is one token, and 8 for being chat
    clock.now += 5
    status = client.get(LIMITS, headers=ADMIN_HEADERS).json()["deployments"]["gpt-demo"]
    assert (status["tokens_used"], status["requests_used"], status["window_resets_in_seconds"]) == (used, 1, 55)
    assert status["request_window_resets_in_seconds"] == 7
    # The request is given back after 12 seconds; the tokens when their minute ends.
    clock.now += 15
    status = client.get(LIMITS, headers=ADMIN_HEADERS).json()["deployments"]["gpt-demo"]
    assert (status["tokens_used"], status["requests_used"], status["window_resets_in_seconds"]) == (used, 0, 40)
    assert status["request_window_resets_in_seconds"] is None

    clock.now += 40
    status = client.get(LIMITS, headers=ADMIN_HEADERS).json()["deployments"]["gpt-demo"]
    assert (status["tokens_used"], status["requests_used"], status["window_resets_in_seconds"]) == (0, 0, None)


@pytest.mark.contract("RATE-LIMIT-MANAGEMENT")
def test_limits_follow_a_deployment_write_and_reset_empties_the_windows(make_client):
    client, _ = limited_client(make_client, chat={"requests_per_minute": 1})
    assert [chat(client).status_code, chat(client).status_code] == [200, 429]

    url = "/foundry/management/deployments/gpt-demo"
    current = client.get(url, headers=ADMIN_HEADERS).json()
    assert current["requests_per_minute"] == 1
    assert client.put(url, headers=ADMIN_HEADERS, json={**current, "requests_per_minute": 3}).status_code == 200
    assert [chat(client).status_code for _ in range(3)] == [200, 200, 429]
    listed = client.get("/foundry/management/deployments", headers=ADMIN_HEADERS).json()["deployments"][0]
    assert (listed["tokens_per_minute"], listed["requests_per_minute"]) == (None, 3)

    # Lowered below what is owed: refused until less than the new limit is owed, not admitted on negative headroom.
    assert client.put(url, headers=ADMIN_HEADERS, json={**current, "requests_per_minute": 1}).status_code == 200
    lowered = chat(client)
    assert (lowered.status_code, lowered.headers["retry-after"]) == (429, "120")
    assert lowered.headers["x-ratelimit-remaining-requests"] == "-2"
    assert lowered.headers["x-ratelimit-reset-requests"] == "180"

    assert client.post("/foundry/management/reset", headers=ADMIN_HEADERS).status_code == 200
    client.app.state.foundry.rate_limits.clock = lambda: 1000.0
    assert [chat(client).status_code, chat(client).status_code] == [200, 429]


@pytest.mark.contract("RATE-LIMIT-MANAGEMENT")
@pytest.mark.parametrize("field", ["tokens_per_minute", "requests_per_minute"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "100", []])
def test_limits_must_be_positive_integers(make_client, field, value):
    document = base_config()
    document["deployments"][0][field] = value
    with pytest.raises(ConfigError, match=f"{field} must be a positive integer or null"):
        make_client(document)
    assert (
        parse_deployment({"name": "d", "model": "m", field: None}, "deployments[0]", SemanticCacheSettings())
        is not None
    )


def test_settling_after_the_window_was_dropped_reports_a_fresh_window():
    limiter = RateLimiter()
    deployment = parse_deployment({"name": "d", "model": "m", "tokens_per_minute": 10}, "d", SemanticCacheSettings())
    admitted = limiter.admit(deployment, 6)
    assert admitted is not None
    limiter._tokens.clear()
    charged = limiter.settle(deployment, admitted, 4)
    assert (charged.allowed, charged.remaining_tokens, charged.reset_tokens_seconds) == (True, 10, 60)
    assert (charged.remaining_requests, charged.reset_requests_seconds, charged.retry_after_seconds) == (None, 0, 1)
    assert limiter.snapshot({"d": deployment})["deployments"]["d"]["tokens_used"] == 0


# --- The limiter itself, with a clock the test moves ----------------------


def _deployment(name, **limits):
    return parse_deployment({"name": name, "model": "m", **limits}, name, SemanticCacheSettings())


def _limiter(**limits):
    limiter = RateLimiter()
    now = [1000.0]
    limiter.clock = lambda: now[0]
    return limiter, now, _deployment("d", **limits)


def test_admission_headers_name_only_the_limits_that_are_set():
    both = Admission(None, 5, 4, 7, 10, 100, 90, 42)
    requests = {
        "x-ratelimit-limit-requests": "5",
        "x-ratelimit-remaining-requests": "4",
        "x-ratelimit-reset-requests": "7",
        "x-ratelimit-renewalperiod-requests": "10",
    }
    tokens = {
        "x-ratelimit-limit-tokens": "100",
        "x-ratelimit-remaining-tokens": "90",
        "x-ratelimit-reset-tokens": "42",
        "x-ratelimit-renewalperiod-tokens": "60",
    }
    assert both.headers() == {**requests, **tokens}
    totals = {name: tokens[name] for name in ("x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens")}
    assert both.headers(totals_only=True) == totals
    assert Admission(None, 5, 4, 7, 10, None, None, 42).headers(totals_only=True) == {}
    assert Admission(None, 5, 4, 7, 10, None, None, 42).headers() == requests
    assert Admission(None, None, None, 7, 10, 100, 90, 42).headers() == tokens


def test_the_limiter_names_the_limit_that_refused():
    limiter, _, by_requests = _limiter(requests_per_minute=1, tokens_per_minute=10)
    assert limiter.admit(by_requests).exceeded is None
    refused = limiter.admit(by_requests)
    assert (refused.allowed, refused.exceeded) == (False, "requests")

    limiter, _, by_tokens = _limiter(tokens_per_minute=10)
    assert limiter.admit(by_tokens, 9).remaining_tokens == 1
    # More than is left is refused, reported as nothing left, and takes nothing.
    too_big = limiter.admit(by_tokens, 2)
    assert (too_big.allowed, too_big.exceeded, too_big.remaining_tokens) == (False, "tokens", 0)
    # A request with no estimate, or a nonsense one, needs one token left and takes none.
    for nothing in (0, -5):
        free = limiter.admit(by_tokens, nothing)
        assert (free.allowed, free.remaining_tokens) == (True, 1)
    # Exactly what is left fits, and closes the window.
    assert limiter.admit(by_tokens, 1).remaining_tokens == 0
    for estimate in (0, 1):
        refused = limiter.admit(by_tokens, estimate)
        assert (refused.allowed, refused.exceeded) == (False, "tokens")


def test_a_refund_gives_tokens_back_to_the_window_they_came_from():
    limiter, now, deployment = _limiter(tokens_per_minute=10)
    admitted = limiter.admit(deployment, 6)
    assert admitted.remaining_tokens == 4
    assert limiter.settle(deployment, admitted).remaining_tokens == 4
    assert limiter.settle(deployment, admitted, 2).remaining_tokens == 6
    assert limiter.settle(deployment, admitted, 50).remaining_tokens == 10  # never more than the limit
    assert limiter.admit(deployment, 6).remaining_tokens == 4
    # The window ended while the request ran: the next one is reported, and nothing is refunded into it.
    now[0] += 60
    late = limiter.settle(deployment, admitted, 6)
    assert (late.remaining_tokens, late.reset_tokens_seconds) == (10, 60)
    assert limiter.admit(deployment, 3).remaining_tokens == 7
    now[0] += 59.9
    assert limiter.settle(deployment, admitted, 1).remaining_tokens == 8


def test_retry_after_counts_down_to_one_second_and_never_below():
    limiter, now, deployment = _limiter(tokens_per_minute=10)
    limiter.admit(deployment, 10)
    assert limiter.admit(deployment).retry_after_seconds == 60
    now[0] += 58.5
    assert limiter.admit(deployment).retry_after_seconds == 2
    assert limiter.snapshot({"d": deployment})["deployments"]["d"]["window_resets_in_seconds"] == 2
    now[0] += 1.0  # half a second left rounds up to one
    assert limiter.admit(deployment).retry_after_seconds == 1
    assert limiter.snapshot({"d": deployment})["deployments"]["d"]["window_resets_in_seconds"] == 1
    now[0] += 0.5  # the window is over: a new one opens
    assert limiter.admit(deployment).allowed
    # The request limit's too: two owed at one a minute, and the limit's worth of that is allowed.
    limiter, now, deployment = _limiter(requests_per_minute=1)
    limiter.admit(deployment)
    now[0] += 1e-3
    assert limiter.admit(deployment).allowed
    for seconds, expected in ((0, 60), (58.5, 2), (1.0, 1), (0.499, 1)):
        now[0] += seconds
        found = limiter.admit(deployment)
        assert (found.exceeded, found.retry_after_seconds) == ("requests", expected)
    now[0] += 1e-2
    assert limiter.admit(deployment).allowed


def test_snapshot_skips_unlimited_deployments_wherever_they_are_listed():
    limiter, _, limited = _limiter(requests_per_minute=3)
    unlimited = _deployment("free")
    found = limiter.snapshot({"free": unlimited, "d": limited, "also-free": unlimited})
    assert found == {
        "window_seconds": 60,
        "deployments": {
            "d": {
                "tokens_per_minute": None,
                "requests_per_minute": 3,
                "request_window_seconds": 60,
                "requests_per_window": 3,
                "tokens_used": 0,
                "requests_used": 0,
                "window_resets_in_seconds": None,
                "request_window_resets_in_seconds": None,
            }
        },
    }


def test_a_short_request_window_renews_alone():
    """One request every 10 seconds, as Azure gives text-embedding-3-small at capacity 1."""
    limiter, now, deployment = _limiter(requests_per_minute=6, request_window_seconds=10, tokens_per_minute=10)
    first = limiter.admit(deployment, 4)
    assert (first.allowed, first.limit_requests, first.remaining_requests) == (True, 1, 0)
    assert (first.reset_requests_seconds, first.reset_tokens_seconds) == (10, 60)
    assert limiter.admit(deployment).exceeded == "requests"
    now[0] += 3
    assert limiter.snapshot({"d": deployment})["deployments"]["d"] == {
        "tokens_per_minute": 10,
        "requests_per_minute": 6,
        "request_window_seconds": 10,
        "requests_per_window": 1,
        "tokens_used": 4,
        "requests_used": 1,
        "window_resets_in_seconds": 57,
        "request_window_resets_in_seconds": 7,
    }
    # The request window is over; the token window is not, and keeps its count.
    now[0] += 7
    usage = limiter.snapshot({"d": deployment})["deployments"]["d"]
    assert (usage["requests_used"], usage["request_window_resets_in_seconds"]) == (0, None)
    assert (usage["tokens_used"], usage["window_resets_in_seconds"]) == (4, 50)
    again = limiter.admit(deployment)
    assert (again.allowed, again.remaining_tokens, again.reset_tokens_seconds) == (True, 6, 50)


def test_the_token_window_reopens_exactly_when_its_minute_ends():
    limiter, now, deployment = _limiter(tokens_per_minute=10)
    limiter.admit(deployment, 10)
    now[0] += 59.9
    assert limiter.admit(deployment).exceeded == "tokens"
    now[0] += 0.1
    assert limiter.admit(deployment).remaining_tokens == 10


def test_when_both_limits_are_spent_the_longer_wait_is_reported():
    limiter, now, deployment = _limiter(requests_per_minute=6, request_window_seconds=10, tokens_per_minute=10)
    limiter.admit(deployment, 10)
    refused = limiter.admit(deployment)
    assert (refused.allowed, refused.exceeded, refused.retry_after_seconds) == (False, "tokens", 60)
    assert (refused.remaining_tokens, refused.remaining_requests) == (0, 0)
    limiter, now, deployment = _limiter(requests_per_minute=60, tokens_per_minute=100)
    for _ in range(60):
        limiter.admit(deployment, 1)
    lowered = _deployment("d", requests_per_minute=30, tokens_per_minute=60)
    refused = limiter.admit(lowered)
    assert (refused.exceeded, refused.retry_after_seconds) == ("requests", 60)  # both end together


@pytest.mark.contract("RATE-LIMIT-REQUESTS")
def test_a_request_window_shorter_than_a_minute(make_client):
    client, clock = limited_client(make_client, chat={"requests_per_minute": 6, "request_window_seconds": 10})

    first, refused = chat(client), chat(client)
    assert [first.status_code, refused.status_code] == [200, 429]
    assert refused.headers["x-ratelimit-limit-requests"] == "1"
    assert refused.headers["x-ratelimit-renewalperiod-requests"] == "10"
    assert refused.headers["retry-after"] == "1"
    # A live deployment with this limit answered two inside ten seconds.
    clock.now += 1
    assert chat(client).status_code == 200
    assert chat(client).headers["retry-after"] == "9"


@pytest.mark.contract("RATE-LIMIT-MANAGEMENT")
@pytest.mark.parametrize("value", [0, 61, True, 1.5, "10", None])
def test_the_request_window_must_fit_in_a_minute(value):
    with pytest.raises(ConfigError, match="request_window_seconds must be an integer from 1 to 60"):
        _deployment("d", request_window_seconds=value)


@pytest.mark.contract("RATE-LIMIT-MANAGEMENT")
def test_the_request_limit_must_divide_into_its_window():
    with pytest.raises(ConfigError, match="a whole number of requests every 10 seconds"):
        _deployment("d", requests_per_minute=10, request_window_seconds=10)
    assert _deployment("d", request_window_seconds=10).requests_per_minute is None


def test_an_answer_reports_the_requests_left_when_it_arrived():
    """Live's first answer of a minute said 9 left and a reset of 6, however long the model took."""
    limiter, now, deployment = _limiter(requests_per_minute=10, tokens_per_minute=100)
    admitted = limiter.admit(deployment, 4)
    now[0] += 4
    charged = limiter.settle(deployment, admitted)
    assert (charged.remaining_requests, charged.reset_requests_seconds) == (9, 6)
    assert (charged.remaining_tokens, charged.reset_tokens_seconds) == (96, 56)


def test_a_limit_that_does_not_divide_a_minute_still_gives_each_request_back_on_time():
    limiter, now, deployment = _limiter(requests_per_minute=7)
    assert [limiter.admit(deployment).remaining_requests for _ in range(8)] == [6, 5, 4, 3, 2, 1, 0, 0]
    refused = limiter.admit(deployment)
    assert (refused.exceeded, refused.retry_after_seconds, refused.reset_requests_seconds) == ("requests", 1, 60)
    now[0] += 1
    assert limiter.admit(deployment).allowed
    for _ in range(7):  # 60/7 seconds each, a sum that does not come to exactly 60
        assert not limiter.admit(deployment).allowed
        now[0] += 60 / 7
        assert limiter.admit(deployment).allowed
    now[0] += 60 + 60 / 7
    assert limiter.snapshot({"d": deployment})["deployments"]["d"]["requests_used"] == 0


def test_requests_owed_are_kept_when_the_limit_changes():
    limiter, now, slow = _limiter(requests_per_minute=1)
    assert [limiter.admit(slow).allowed, limiter.admit(slow).allowed] == [True, False]
    faster = _deployment("d", requests_per_minute=3)
    assert [limiter.admit(faster).remaining_requests for _ in range(3)] == [1, 0, 0]
    # Only a token limit: nothing is owed and nothing is kept.
    tokens_only = _deployment("d", tokens_per_minute=10)
    unlimited = limiter.admit(tokens_only)
    assert (unlimited.remaining_requests, unlimited.reset_requests_seconds) == (None, 0)
    assert limiter.admit(faster).allowed is False


# --- A limit lowered below what is already owed ---------------------------


def test_a_lowered_request_limit_refuses_until_less_than_it_is_owed():
    limiter, now, three = _limiter(requests_per_minute=3)
    assert [limiter.admit(three).remaining_requests for _ in range(4)] == [2, 1, 0, 0]
    one = _deployment("d", requests_per_minute=1)
    # Three owed, given back one a minute now: after 120 seconds one is owed, and any less lets a request in.
    refused = limiter.admit(one)
    assert (refused.allowed, refused.exceeded, refused.retry_after_seconds) == (False, "requests", 120)
    # What is left is unclamped.
    assert (refused.limit_requests, refused.remaining_requests, refused.reset_requests_seconds) == (1, -2, 180)
    # A refusal leaves the debt as it was, however many there are.
    for _ in range(3):
        assert not limiter.admit(one).allowed
    assert limiter.snapshot({"d": one})["deployments"]["d"]["requests_used"] == 3
    # Partway through a request the debt is fractional and still refuses.
    now[0] += 70
    partway = limiter.admit(one)
    assert (partway.exceeded, partway.retry_after_seconds, partway.remaining_requests) == ("requests", 50, -1)
    assert partway.reset_requests_seconds == 110
    now[0] += 50
    last = limiter.admit(one)
    assert (last.exceeded, last.retry_after_seconds, last.remaining_requests) == ("requests", 1, 0)
    now[0] += 1
    admitted = limiter.admit(one)
    assert (admitted.allowed, admitted.remaining_requests, admitted.reset_requests_seconds) == (True, -1, 119)
    assert not limiter.admit(one).allowed


def test_a_lowered_limit_in_a_short_window_waits_at_the_new_rate():
    limiter, now, two = _limiter(requests_per_minute=12, request_window_seconds=10)
    assert [limiter.admit(two).allowed for _ in range(3)] == [True, True, False]
    one = _deployment("d", requests_per_minute=6, request_window_seconds=10)
    refused = limiter.admit(one)
    assert (refused.exceeded, refused.retry_after_seconds, refused.limit_requests) == ("requests", 10, 1)
    assert (refused.remaining_requests, refused.reset_requests_seconds) == (-1, 20)
    now[0] += 9
    assert limiter.admit(one).retry_after_seconds == 1
    now[0] += 1.1
    assert limiter.admit(one).allowed


def test_a_lowered_request_limit_with_a_token_limit_names_the_longer_wait():
    limiter, _, three = _limiter(requests_per_minute=3, tokens_per_minute=100)
    assert all(limiter.admit(three, 10).allowed for _ in range(3))
    # Both spent: the requests take 120 seconds, the tokens 60.
    lowered = _deployment("d", requests_per_minute=1, tokens_per_minute=20)
    refused = limiter.admit(lowered)
    assert (refused.exceeded, refused.retry_after_seconds, refused.remaining_tokens) == ("requests", 120, 0)
    assert refused.remaining_requests == -2
    # Only the request limit is spent: the tokens left do not let it through.
    refused = limiter.admit(_deployment("d", requests_per_minute=1, tokens_per_minute=100))
    assert (refused.exceeded, refused.retry_after_seconds, refused.remaining_tokens) == ("requests", 120, 70)

    # One owed over a limit of 30 is back in 2 seconds; with the tokens spent too, their 60 seconds are named.
    limiter, _, sixty = _limiter(requests_per_minute=60, tokens_per_minute=100)
    assert all(limiter.admit(sixty, 1).allowed for _ in range(31))
    refused = limiter.admit(_deployment("d", requests_per_minute=30, tokens_per_minute=20))
    assert (refused.exceeded, refused.retry_after_seconds, refused.remaining_tokens) == ("tokens", 60, 0)
    assert (refused.remaining_requests, refused.reset_requests_seconds) == (-1, 62)
    refused = limiter.admit(_deployment("d", requests_per_minute=30, tokens_per_minute=100))
    assert (refused.exceeded, refused.retry_after_seconds, refused.remaining_tokens) == ("requests", 2, 69)
    assert limiter.snapshot({"d": sixty})["deployments"]["d"]["requests_used"] == 31


def test_an_admitted_request_builds_no_refusal(monkeypatch):
    import app.rate_limits as rate_limits

    built = []
    monkeypatch.setattr(
        rate_limits, "replace", lambda *args, **changes: built.append(changes) or replace(*args, **changes)
    )
    limiter, now, deployment = _limiter(requests_per_minute=2, tokens_per_minute=10)
    first = limiter.admit(deployment, 4)
    assert (first.exceeded, first.remaining_requests, first.remaining_tokens) == (None, 1, 6)
    assert (first.reset_requests_seconds, first.reset_tokens_seconds, first.retry_requests_seconds) == (30, 60, 1)
    assert limiter.admit(deployment, 3).remaining_tokens == 3
    assert built == []
    # A refusal builds only the one it returns.
    assert limiter.admit(deployment).exceeded == "requests"
    assert built == [{"exceeded": "requests"}]
    built.clear()
    now[0] += 59
    assert limiter.admit(_deployment("d", tokens_per_minute=10), 4).exceeded == "tokens"
    assert built == [{"exceeded": "tokens", "remaining_tokens": 0}]


@pytest.mark.contract("RATE-LIMIT-TOKENS")
def test_a_deeply_nested_prompt_is_refused_and_not_a_server_error(make_client):
    """The estimate on arrival reads a prompt before it is checked, however deep it goes."""
    client, _ = limited_client(
        make_client, chat={"tokens_per_minute": 10_000}, embeddings={"tokens_per_minute": 10_000}
    )
    for depth in (900, 5000):
        nested = "[" * depth + "]" * depth
        for path, field in ((EMBEDDINGS_PATH, "input"), (CHAT_PATH, "messages"), ("/openai/v1/responses", "input")):
            refused = client.post(
                path,
                headers={**API_HEADERS, "content-type": "application/json"},
                content=f'{{"model": "gpt-demo", "{field}": {nested}}}',
            )
            assert refused.status_code == 400, (path, depth)
