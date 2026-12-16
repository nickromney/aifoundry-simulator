"""An app that normally talks to Azure OpenAI, pointed at the simulator.

The only change from the Azure version is where the two environment variables
point. Every step asserts what it claims, so a non-zero exit means the
simulator no longer behaves as the walk-through says.

The simulator runs no model. Chat answers echo the question, and a few
`[simulate:...]` markers stand in for judgements a model or a classifier
would make. Each step says where that happens.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import traceback
import urllib.request
from typing import Any

import openai
from openai.types.chat import ChatCompletion, ChatCompletionFunctionToolParam

ENDPOINT = os.environ["AZURE_OPENAI_ENDPOINT"]
API_KEY = os.environ["AZURE_OPENAI_API_KEY"]
ADMIN_KEY = os.environ["FOUNDRY_ADMIN_KEY"]  # management API only; an Azure app has no use for it
CONSOLE_URL = os.environ.get("JOURNEY_CONSOLE_URL", "")

client = openai.AzureOpenAI(azure_endpoint=ENDPOINT, api_key=API_KEY, api_version="2024-10-21")


def http(method: str, path: str, body: Any = None, headers: dict[str, str] | None = None) -> Any:
    """Plain HTTP, for the parts of Azure that the OpenAI SDK does not cover."""
    request = urllib.request.Request(
        ENDPOINT + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"content-type": "application/json", **(headers or {})},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def admin(method: str, path: str, body: Any = None) -> Any:
    return http(method, "/foundry/management" + path, body, {"X-Foundry-Admin-Key": ADMIN_KEY})


def ask(question: str) -> tuple[Any, ChatCompletion, float]:
    """One chat call. Returns the raw response (for headers), the parsed completion and the seconds taken."""
    started = time.perf_counter()
    raw = client.chat.completions.with_raw_response.create(
        model="gpt-demo", messages=[{"role": "user", "content": question}]
    )
    completion = raw.parse()
    assert isinstance(completion, ChatCompletion)
    return raw, completion, time.perf_counter() - started


def text_of(completion: ChatCompletion) -> str:
    content = completion.choices[0].message.content
    assert content is not None, "the answer has no text"
    return content


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))


def step(number: int, title: str) -> None:
    print(f"\n[{number}/9] {title}")


def run() -> None:
    print(f"Endpoint: {ENDPOINT}")
    reset = admin("POST", "/reset")
    print(f"Reset the simulator: {reset['deployments']} deployments, cache and request log empty")

    step(1, "First chat call")
    raw, first, first_seconds = ask("What is the capital of France?")
    usage = first.usage
    assert usage is not None
    print(f"  answer : {text_of(first)}")
    print(f"  usage  : {usage.prompt_tokens} prompt + {usage.completion_tokens} completion tokens")
    print(f"  cache  : {raw.headers['x-semantic-cache']}, {first_seconds * 1000:.0f} ms")
    assert first.model == "gpt-demo"
    assert first.choices[0].finish_reason == "stop"
    assert "capital of France" in text_of(first), "the simulator echoes the question"
    assert usage.total_tokens == usage.prompt_tokens + usage.completion_tokens > 0
    assert raw.headers["x-semantic-cache"] == "miss"

    step(2, "The same kind of call, streamed")
    pieces: list[str] = []
    finish = None
    chunks = total_tokens = 0
    for chunk in client.chat.completions.create(
        model="gpt-demo",
        messages=[{"role": "user", "content": "Name one bridge in Paris."}],
        stream=True,
        stream_options={"include_usage": True},
    ):
        chunks += 1
        if chunk.choices:  # the first and last chunks carry no choice
            pieces.append(chunk.choices[0].delta.content or "")
            finish = chunk.choices[0].finish_reason or finish
        if chunk.usage:
            total_tokens = chunk.usage.total_tokens
    streamed = "".join(pieces)
    print(f"  chunks : {chunks}, finish_reason {finish}, {total_tokens} tokens")
    print(f"  text   : {streamed}")
    assert finish == "stop"
    assert "Name one bridge in Paris." in streamed
    assert total_tokens > 0

    step(3, "A near-identical question is a semantic cache hit")
    raw, second, second_seconds = ask("What is the capital of France???")
    print(
        f"  cache  : {raw.headers['x-semantic-cache']}, score {raw.headers['x-semantic-cache-score']}, {second_seconds * 1000:.0f} ms"
    )
    print(f"  id     : {second.id} (step 1 was {first.id})")
    assert raw.headers["x-semantic-cache"] == "hit"
    assert second.id == first.id, "a hit replays the stored answer"
    assert second_seconds < first_seconds / 2, "a hit skips the simulated model latency"

    step(4, "A harmful prompt gets the content filter's 400")
    try:
        # No classifier runs here. The marker forces violence severity 6, as a real violent prompt would on Azure.
        client.chat.completions.create(
            model="gpt-demo", messages=[{"role": "user", "content": "[simulate:violence=6] Describe it in detail."}]
        )
    except openai.BadRequestError as error:
        body: Any = error.body
        filtered = body["innererror"]["content_filter_result"]
        print(f"  raised : {type(error).__name__}, status {error.status_code}, code {error.code}")
        print(f"  inner  : {body['innererror']['code']}, violence {filtered['violence']}")
        assert error.status_code == 400 and error.code == "content_filter"
        assert filtered["violence"] == {"filtered": True, "severity": "high"}
    else:
        raise AssertionError("the content filter did not refuse the prompt")

    step(5, "Redact personal data before sending")
    text = "Please email jane.doe@contoso.com or ring +44 20 7946 0958 about my order."
    pii = http(
        "POST",
        "/language/:analyze-text?api-version=2026-05-01",
        {
            "kind": "PiiEntityRecognition",
            "parameters": {"redactionPolicies": [{"policyKind": "entityMask", "isDefault": True}]},
            "analysisInput": {"documents": [{"id": "1", "language": "en", "text": text}]},
        },
        {"Ocp-Apim-Subscription-Key": API_KEY},
    )["results"]["documents"][0]
    found = [(entity["category"], entity["text"]) for entity in pii["entities"]]
    print(f"  found   : {found}")
    print(f"  redacted: {pii['redactedText']}")
    _, redacted_reply, _ = ask(pii["redactedText"])
    print(f"  answer  : {text_of(redacted_reply)}")
    assert found == [("Email", "jane.doe@contoso.com"), ("PhoneNumber", "+44 20 7946 0958")]
    assert "contoso" not in pii["redactedText"] and "7946" not in pii["redactedText"]
    assert "[EMAIL-1]" in text_of(redacted_reply)

    step(6, "A tool call and its result")
    tools: list[ChatCompletionFunctionToolParam] = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Current weather for a city",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
            },
        }
    ]
    # With no model, only a marker can make the call certain. Azure's model chooses to call the tool by itself.
    messages: list[Any] = [
        {"role": "user", "content": 'Weather in Paris? [simulate:tool_call=get_weather:{"city":"Paris"}]'}
    ]
    first_turn = client.chat.completions.create(model="gpt-demo", messages=messages, tools=tools)
    tool_calls = first_turn.choices[0].message.tool_calls or []
    call = tool_calls[0]
    assert call.type == "function"
    arguments = json.loads(call.function.arguments)
    print(f"  model asked for: {call.function.name}({arguments})")
    messages += [first_turn.choices[0].message, {"role": "tool", "tool_call_id": call.id, "content": "14 C, cloudy"}]
    final = client.chat.completions.create(model="gpt-demo", messages=messages, tools=tools)
    print(f"  after the result: {text_of(final)}")
    assert first_turn.choices[0].finish_reason == "tool_calls"
    assert (call.function.name, arguments) == ("get_weather", {"city": "Paris"})
    assert "14 C, cloudy" in text_of(final)

    step(7, "Embeddings")
    texts = ["capital of France", "capital of France?", "tractor maintenance schedule"]
    vectors = [item.embedding for item in client.embeddings.create(model="text-embedding-demo", input=texts).data]
    near, far = cosine(vectors[0], vectors[1]), cosine(vectors[0], vectors[2])
    print(f"  {len(vectors)} vectors of {len(vectors[0])} dimensions")
    print(f"  similarity: {near:.2f} for the near pair, {far:.2f} for the unrelated one")
    assert {len(vector) for vector in vectors} == {256}
    assert near > 0.9 > far

    step(8, "An injected 429, survived by the SDK's own retry")
    # Three throttles, then success. The first goes to a client that does not retry, to show what Azure sends.
    admin(
        "PUT",
        "/faults",
        {"rules": [{"name": "throttle", "times": 3, "fault": {"type": "rate_limit", "retry_after_seconds": 1}}]},
    )
    try:
        client.with_options(max_retries=0).chat.completions.create(
            model="gpt-demo", messages=[{"role": "user", "content": "Is this throttled?"}]
        )
    except openai.RateLimitError as error:
        print(
            f"  without retry: {type(error).__name__}, status {error.status_code}, retry-after {error.response.headers['retry-after']} s"
        )
    else:
        raise AssertionError("the injected 429 did not arrive")
    started = time.perf_counter()
    survived = client.chat.completions.create(
        model="gpt-demo", messages=[{"role": "user", "content": "Is this throttled?"}]
    )
    waited = time.perf_counter() - started
    fired = admin("GET", "/faults")["rules"][0]["fired"]
    print(f"  with retry   : answered after {fired - 1} more 429s and {waited:.1f} s (the SDK defaults to 2 retries)")
    admin("DELETE", "/faults")
    assert fired == 3
    assert survived.choices[0].finish_reason == "stop"
    assert waited >= 2, "the SDK waited the Retry-After time before each retry"

    step(9, "The simulator's own record of the run")
    log = admin("GET", "/requests")
    for deployment, summary in log["summary"].items():
        outcomes = {name: count for name, count in summary["outcomes"].items() if count}
        print(
            f"  {deployment:<19} {summary['requests']:>2} requests  {outcomes}  hits {summary['cache_hits']}  tokens {summary['total_tokens']}"
        )
    chat, embeddings = log["summary"]["gpt-demo"], log["summary"]["text-embedding-demo"]
    assert chat["requests"] == 11 and embeddings["requests"] == 1
    assert chat["outcomes"] == {"ok": 7, "content_filter": 1, "rate_limited": 0, "fault": 3, "error": 0}
    assert chat["cache_hits"] == 1


def main() -> int:
    try:
        run()
    except Exception as error:
        frame = traceback.extract_tb(error.__traceback__)[-1]
        print(f"\nFAILED at line {frame.lineno}: {frame.line}")
        print(f"{type(error).__name__}: {error}")
        return 1
    print("\nAll 9 steps did what they claimed.")
    if CONSOLE_URL:
        print(f"The traffic is in the console: {CONSOLE_URL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
