# Test your app against the simulator

For a person or a coding agent that has an app calling Azure Foundry and wants
integration tests for it. Nothing in this repository needs to change.

1. Start the simulator from this repository with `make up`. It listens on
   `http://localhost:8020`.
2. Point your app's endpoint and key at it, as in `conftest.py` below.
3. Create a deployment with the name your app already uses.
4. Put a trigger in the prompt, or a fault rule on the simulator, for each case
   you want to force.

## Force each case

| To test | Do this | You get |
| --- | --- | --- |
| An ordinary answer | Send any prompt | An echo that contains your last message |
| What the model was sent | Read the echo | Your text as it arrived, after any redaction |
| A tool call | Put `[simulate:tool_call=name:{"arg":"value"}]` in the last user message, or set `tool_choice` | A call to that declared tool. The next answer echoes your tool's result |
| JSON output | Send `response_format` with a schema | The smallest value that fits the schema |
| A blocked prompt | Put `[simulate:violence=6]` in the prompt | 400 `content_filter` |
| A blocked answer | Put `[simulate:output-violence=6]` in the prompt | `finish_reason: content_filter` |
| A jailbreak attempt | Put `[simulate:jailbreak]` in the prompt | 400 `content_filter`, with `jailbreak` detected |
| Personal data | Send an email address or phone number to the Language API | It is masked. Force a name with `[simulate:pii=Person:Jane Doe]` |
| A busy service | `PUT /foundry/management/faults` with `"type": "rate_limit"` | 429 with `Retry-After`, as many times as `times` says |
| An outage | The same, with `"type": "server_error"` or `"service_unavailable"` | 500 or 503 |

More on each: [MODEL-SERVING.md](MODEL-SERVING.md), [CONTENT-SAFETY.md](CONTENT-SAFETY.md),
[PII.md](PII.md), [FAULTS-AND-RESET.md](FAULTS-AND-RESET.md).

## A working example

The app under test has a function `support.reply(question)`. It redacts the
question, calls the `support-chat` deployment with one tool, `order_status`, and
returns a polite message when a prompt is blocked or the service is busy. These two
files test it.

`conftest.py`:

```python
import json
import os
import urllib.request

import pytest

SIMULATOR = os.environ.get("SIMULATOR_URL", "http://localhost:8020")
os.environ["AZURE_OPENAI_ENDPOINT"] = SIMULATOR
os.environ["AZURE_OPENAI_API_KEY"] = "local-foundry-key-alpha"


def manage(method, path, body=None):
    request = urllib.request.Request(
        f"{SIMULATOR}/foundry/management{path}",
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"content-type": "application/json", "X-Foundry-Admin-Key": "local-foundry-admin-key"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read() or "null")


@pytest.fixture(autouse=True)
def simulator():
    """Each test starts from the config file, plus a deployment with the app's own name."""
    manage("POST", "/reset")
    manage("PUT", "/deployments/support-chat", {"model": "gpt-4o-mini", "kind": "chat"})
    return manage
```

`test_app.py`:

```python
import support


def throttle(times):
    return {"rules": [{"name": "busy", "times": times, "fault": {"type": "rate_limit", "retry_after_seconds": 1}}]}


def test_answer_and_redaction():
    answer = support.reply("I am jane@contoso.com, where is my parcel?")
    assert "where is my parcel?" in answer  # the answer echoes what the model was sent
    assert "jane@contoso.com" not in answer


def test_tool_call():
    answer = support.reply('Where is it? [simulate:tool_call=order_status:{"order_id":"A1"}]')
    assert "Order A1 is out for delivery" in answer


def test_blocked_prompt():
    assert support.reply("[simulate:violence=6]") == "Sorry, I can't help with that."


def test_retry_succeeds(simulator):
    simulator("PUT", "/faults", throttle(times=2))  # the SDK retries twice by default
    assert "parcel" in support.reply("Where is my parcel?")
    assert simulator("GET", "/faults")["rules"][0]["fired"] == 2


def test_still_busy(simulator):
    simulator("PUT", "/faults", throttle(times=3))
    assert support.reply("Where is my parcel?").startswith("We're busy")
```

## Things that catch people out

- **Retries hide faults.** The `openai` client retries a 429 or 5xx twice. Two faults
  end in success; three reach your code. Read `fired` in
  `GET /foundry/management/faults` to see how many were used.
- **State is shared.** One simulator has one set of faults, limits and cached answers.
  Reset before each test, and give parallel test workers a simulator each.
- **The cache can answer for the model.** `gpt-demo` has the semantic cache on, so a
  repeated prompt returns the first answer. A deployment you create has it off.
- **A reset clears everything**, the request log included. Don't run the example against
  a simulator someone else is using. Create deployments after the reset, or put them in
  a config file.
- **A new deployment has the `default` content filter** unless you set `content_filter`.
  `null` turns filtering off.
- **`model` is a deployment name.** An unknown one is 404 `DeploymentNotFound`.
- **Keep the `api-version` your app already sends.** The Language API takes `2022-05-01`,
  `2023-04-01`, `2025-11-01`, `2025-11-15-preview` and `2026-05-01`. A missing or unknown
  one is 404 `Resource not found`.

## Use a config file instead

This is the smallest useful one. [Configuration](../README.md#configuration) shows
how to mount it.

```json
{
  "auth": {"api_keys": ["test-key"], "admin_keys": ["test-admin"]},
  "deployments": [{"name": "support-chat", "model": "gpt-4o-mini", "kind": "chat"}]
}
```

## Don't test these here

No model runs, so these tests would pass or fail for no reason. Run them against a
real deployment:

- Whether an answer is correct, useful or well written.
- Whether the model would choose to call a tool.
- Whether a real harmful prompt is blocked, or real personal data is found.
- Token counts, cost, or your real quota.
- Search or similarity quality.

[FIDELITY.md](FIDELITY.md) compares the simulator with live Azure in full.
