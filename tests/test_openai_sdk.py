"""The official ``openai`` client, unmodified, against the simulator.

The other tests speak raw HTTP. These drive the same app through the SDK's
own request building, response parsing, streaming decoder, error mapping and
retry loop, so a wire detail the SDK depends on cannot drift unnoticed. The
client talks to the app in-process over ASGI; no socket is opened.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
import openai
import pytest

from app.main import create_app
from tests.conftest import ADMIN_HEADERS, API_KEY, base_config

BASE_URL = "http://foundry.test"
API_VERSION = "2024-10-21"


@pytest.fixture
def sdk(tmp_path):
    """Run ``scenario(azure_client, v1_client, admin)`` against a fresh app and return its result."""

    def run(
        scenario: Callable[..., Awaitable[Any]], *, config: dict[str, Any] | None = None, max_retries: int = 0
    ) -> Any:
        path = tmp_path / "foundry.json"
        path.write_text(json.dumps(config or base_config()), encoding="utf-8")
        transport = httpx2.ASGITransport(app=create_app(path))

        async def main() -> Any:
            async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL) as http:
                azure = openai.AsyncAzureOpenAI(
                    azure_endpoint=BASE_URL,
                    api_version=API_VERSION,
                    api_key=API_KEY,
                    http_client=http,
                    max_retries=max_retries,
                )
                v1 = openai.AsyncOpenAI(
                    base_url=f"{BASE_URL}/openai/v1", api_key=API_KEY, http_client=http, max_retries=max_retries
                )

                async def admin(method: str, path: str, body: Any = None) -> Any:
                    response = await http.request(method, path, headers=ADMIN_HEADERS, json=body)
                    assert response.status_code < 300, response.text
                    return response.json()

                return await scenario(azure, v1, admin)

        return asyncio.run(main())

    return run


USER = [{"role": "user", "content": "Hello from the SDK"}]


@pytest.mark.contract("SDK-OPENAI-AZURE")
def test_azure_client_chat_completion(sdk):
    async def scenario(azure, v1, admin):
        return await azure.chat.completions.create(model="gpt-demo", messages=USER)

    completion = sdk(scenario)
    assert completion.model == "gpt-demo"
    assert completion.choices[0].finish_reason == "stop"
    assert "Hello from the SDK" in completion.choices[0].message.content
    usage = completion.usage
    assert usage.total_tokens == usage.prompt_tokens + usage.completion_tokens > 0


@pytest.mark.contract("SDK-OPENAI-AZURE")
def test_azure_client_streams_a_chat_completion_with_usage(sdk):
    async def scenario(azure, v1, admin):
        stream = await azure.chat.completions.create(
            model="gpt-demo", messages=USER, stream=True, stream_options={"include_usage": True}
        )
        return [chunk async for chunk in stream]

    chunks = sdk(scenario)
    text = "".join(chunk.choices[0].delta.content or "" for chunk in chunks if chunk.choices)
    assert "Hello from the SDK" in text
    assert [chunk.choices[0].finish_reason for chunk in chunks if chunk.choices][-1] == "stop"
    assert chunks[-1].usage is not None and chunks[-1].usage.total_tokens > 0


@pytest.mark.contract("SDK-OPENAI-AZURE")
def test_azure_client_embeddings(sdk):
    async def scenario(azure, v1, admin):
        return await azure.embeddings.create(model="text-embedding-demo", input=["alpha", "beta"])

    result = sdk(scenario)
    assert [item.index for item in result.data] == [0, 1]
    assert {len(item.embedding) for item in result.data} == {256}
    assert result.usage.total_tokens > 0


@pytest.mark.contract("SDK-OPENAI-AZURE")
def test_azure_client_maps_the_simulators_errors(sdk):
    async def scenario(azure, v1, admin):
        raised = {}
        for name, call in {
            "filtered": lambda: azure.chat.completions.create(
                model="gpt-demo", messages=[{"role": "user", "content": "[simulate:violence=6]"}]
            ),
            "missing": lambda: azure.chat.completions.create(model="absent", messages=USER),
            "bad_key": lambda: azure.with_options(api_key="wrong").chat.completions.create(
                model="gpt-demo", messages=USER
            ),
        }.items():
            with pytest.raises(openai.APIStatusError) as caught:
                await call()
            raised[name] = caught.value
        return raised

    raised = sdk(scenario)
    assert isinstance(raised["filtered"], openai.BadRequestError)
    assert raised["filtered"].code == "content_filter"
    assert raised["filtered"].body["innererror"]["code"] == "ResponsibleAIPolicyViolation"
    assert isinstance(raised["missing"], openai.NotFoundError)
    assert raised["missing"].code == "DeploymentNotFound"
    assert isinstance(raised["bad_key"], openai.AuthenticationError)


@pytest.mark.contract("SDK-OPENAI-V1")
def test_v1_client_chat_responses_and_models(sdk):
    async def scenario(azure, v1, admin):
        chat = await v1.chat.completions.create(model="gpt-demo", messages=USER)
        created = await v1.responses.create(model="gpt-demo", input="Hello from the SDK")
        fetched = await v1.responses.retrieve(created.id)
        items = await v1.responses.input_items.list(created.id)
        await v1.responses.delete(created.id)
        with pytest.raises(openai.NotFoundError):
            await v1.responses.retrieve(created.id)
        models = [model.id async for model in v1.models.list()]
        return chat, created, fetched, items, models

    chat, created, fetched, items, models = sdk(scenario)
    assert "Hello from the SDK" in chat.choices[0].message.content
    assert created.status == "completed"
    assert "Hello from the SDK" in created.output_text
    assert fetched.id == created.id
    assert items.data[0].role == "user"
    assert {"gpt-demo", "text-embedding-demo"} <= set(models)


@pytest.mark.contract("SDK-OPENAI-V1")
def test_v1_client_streams_a_response(sdk):
    async def scenario(azure, v1, admin):
        stream = await v1.responses.create(model="gpt-demo", input="Hello from the SDK", stream=True)
        return [event async for event in stream]

    events = sdk(scenario)
    kinds = [event.type for event in events]
    assert kinds[0] == "response.created"
    assert kinds[-1] == "response.completed"
    text = "".join(event.delta for event in events if event.type == "response.output_text.delta")
    assert "Hello from the SDK" in text


@pytest.mark.contract("SDK-OPENAI-RETRY")
def test_the_sdk_raises_rate_limit_error_with_the_simulators_headers(sdk):
    config = base_config()
    config["deployments"][0]["requests_per_minute"] = 1

    async def scenario(azure, v1, admin):
        # A burst gets one more than the limit, as live.
        for _ in range(2):
            await azure.chat.completions.create(model="gpt-demo", messages=USER)
        with pytest.raises(openai.RateLimitError) as caught:
            await azure.chat.completions.create(model="gpt-demo", messages=USER)
        return caught.value

    error = sdk(scenario, config=config)
    assert error.status_code == 429
    assert error.code == "rate_limit_exceeded"
    assert int(error.response.headers["retry-after"]) >= 1
    assert error.response.headers["x-ratelimit-remaining-requests"] == "-1"


@pytest.mark.contract("SDK-OPENAI-RETRY")
def test_the_sdk_retries_injected_faults_and_succeeds(sdk):
    """The SDK's own retry loop rides out two injected failures, honouring Retry-After."""

    async def scenario(azure, v1, admin):
        await admin(
            "PUT",
            "/foundry/management/faults",
            {
                "rules": [
                    {"name": "throttle", "times": 1, "fault": {"type": "rate_limit", "retry_after_seconds": 0}},
                    {"name": "down", "times": 1, "fault": {"type": "service_unavailable"}},
                ]
            },
        )
        raw = await azure.chat.completions.with_raw_response.create(model="gpt-demo", messages=USER)
        return raw, await admin("GET", "/foundry/management/faults")

    raw, faults = sdk(scenario, max_retries=2)
    assert raw.status_code == 200
    assert raw.retries_taken == 2
    assert "Hello from the SDK" in raw.parse().choices[0].message.content
    assert {rule["name"]: rule["fired"] for rule in faults["rules"]} == {"throttle": 1, "down": 1}


@pytest.mark.contract("SDK-OPENAI-V1")
def test_v1_client_parses_tool_calls_structured_output_and_conversations(sdk):
    weather = {
        "name": "get_weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    }

    async def scenario(azure, v1, admin):
        chat = await azure.chat.completions.create(
            model="gpt-demo",
            messages=USER,
            tools=[{"type": "function", "function": weather}],
            tool_choice="required",
        )
        chunks = [
            chunk
            async for chunk in await v1.chat.completions.create(
                model="gpt-demo",
                messages=USER,
                tools=[{"type": "function", "function": weather}],
                tool_choice="required",
                stream=True,
            )
        ]
        called = await v1.responses.create(
            model="gpt-demo", input="Weather?", tools=[{"type": "function", **weather}], tool_choice="required"
        )
        answered = await v1.responses.create(
            model="gpt-demo",
            previous_response_id=called.id,
            input=[{"type": "function_call_output", "call_id": called.output[0].call_id, "output": "sunny"}],
        )
        async with v1.responses.stream(
            model="gpt-demo", input="Weather?", tools=[{"type": "function", **weather}], tool_choice="required"
        ) as stream:
            streamed = [event.type async for event in stream]
        # Only a project serves conversations, as live.
        project = v1.with_options(base_url=f"{BASE_URL}/api/projects/demo/openai/v1")
        conversation = await project.conversations.create(items=[{"role": "user", "content": "First"}])
        in_conversation = await project.responses.create(model="auto", input="Second", conversation=conversation.id)
        items = [item async for item in project.conversations.items.list(conversation.id, order="asc")]
        deleted = await project.conversations.delete(conversation.id)
        return chat, chunks, called, answered, streamed, in_conversation, items, deleted

    chat, chunks, called, answered, streamed, in_conversation, items, deleted = sdk(scenario)
    call = chat.choices[0].message.tool_calls[0]
    assert chat.choices[0].finish_reason == "tool_calls"
    assert (call.function.name, json.loads(call.function.arguments)) == ("get_weather", {"city": ""})
    pieces = [
        c.choices[0].delta.tool_calls[0].function.arguments
        for c in chunks
        if c.choices and c.choices[0].delta.tool_calls
    ]
    assert json.loads("".join(pieces)) == {"city": ""}
    assert called.output[0].type == "function_call" and called.output[0].name == "get_weather"
    assert 'The tool returned: "sunny"' in answered.output_text
    assert "response.function_call_arguments.done" in streamed and streamed[-1] == "response.completed"
    assert in_conversation.model == "gpt-demo" and in_conversation.conversation.id.startswith("conv_")
    assert [item.type for item in items] == ["message", "message", "message"]
    assert deleted.deleted is True


@pytest.mark.contract("SDK-OPENAI-V1")
def test_v1_client_pages_through_a_responses_input_items(sdk):
    async def scenario(azure, v1, admin):
        created = await v1.responses.create(
            model="gpt-demo", input=[{"role": "user", "content": f"input {n}"} for n in range(45)]
        )
        first = await v1.responses.input_items.list(created.id)
        newest = [item async for item in v1.responses.input_items.list(created.id)]
        oldest = [item async for item in v1.responses.input_items.list(created.id, order="asc", limit=7)]
        return first, newest, oldest

    first, newest, oldest = sdk(scenario)
    assert len(first.data) == 20 and first.has_more is True
    assert [item.content[0].text for item in oldest] == [f"input {n}" for n in range(45)]
    assert [item.id for item in newest] == [item.id for item in reversed(oldest)]
