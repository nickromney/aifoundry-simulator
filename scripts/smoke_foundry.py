"""Core smoke: inference surfaces, auth, streaming, management."""

from __future__ import annotations

from smoke_common import (
    ADMIN_HEADERS,
    API_HEADERS,
    EMBEDDINGS_PATH,
    chat,
    check_health,
    client,
    require,
    retry_call,
)


def smoke_root_hint() -> None:
    with client() as http:
        payload = http.get("/").json()
    require(payload["service"] == "aifoundry-simulator", f"unexpected root payload: {payload}")
    require("azure_openai_chat" in payload["entrypoints"], "root hint missing entrypoints")


def smoke_auth() -> None:
    missing = chat("hello", key=None)
    require(missing.status_code == 401, f"expected 401 without api-key, got {missing.status_code}")
    invalid = chat("hello", key="not-a-real-key")
    require(invalid.status_code == 401, f"expected 401 with invalid key, got {invalid.status_code}")


def smoke_chat() -> dict:
    response = retry_call(lambda: chat("Say hello to the Foundry simulator."))
    require(response.status_code == 200, f"expected 200 completion, got {response.status_code}: {response.text}")
    payload = response.json()
    require(int(payload["usage"]["total_tokens"]) > 0, f"expected usage in payload, got {payload}")
    require(response.headers.get("x-ms-region") == "local-simulator", "expected x-ms-region header")
    require("x-request-id" in response.headers, "expected x-request-id header")
    for header in (
        "apim-request-id",
        "x-ms-client-request-id",
        "x-ratelimit-limit-requests",
        "x-ratelimit-limit-tokens",
    ):
        require(header in response.headers, f"expected a {header} header")
    require("prompt_filter_results" in payload, "expected RAI annotations on filtered deployment")
    return payload


def smoke_api_version_required() -> None:
    with client() as http:
        response = http.post(
            "/openai/deployments/gpt-demo/chat/completions",
            headers=API_HEADERS,
            json={"messages": [{"role": "user", "content": "hi"}]},
        )
    require(response.status_code == 404, f"expected 404 without api-version, got {response.status_code}")
    require(response.json()["error"]["message"] == "Resource not found", "unexpected api-version error")


def smoke_v1() -> None:
    with client() as http:
        response = http.post(
            "/openai/v1/chat/completions",
            headers=API_HEADERS,
            json={"model": "gpt-demo", "messages": [{"role": "user", "content": "hello v1"}]},
        )
        require(response.status_code == 200, f"expected 200 from v1 chat, got {response.status_code}: {response.text}")
        models = http.get("/openai/v1/models", headers=API_HEADERS)
        ids = {item["id"] for item in models.json()["data"]}
        require("gpt-demo" in ids, f"expected gpt-demo in model list, got {ids}")
        responses_api = http.post(
            "/openai/v1/responses",
            headers=API_HEADERS,
            json={"model": "gpt-demo", "input": "Answer briefly"},
        )
        require(responses_api.status_code == 200, f"expected 200 from responses, got {responses_api.status_code}")
        response_id = responses_api.json()["id"]
        retrieved = http.get(f"/openai/v1/responses/{response_id}", headers=API_HEADERS)
        require(retrieved.status_code == 200, f"expected stored response retrieval, got {retrieved.status_code}")
        input_items = http.get(f"/openai/v1/responses/{response_id}/input_items", headers=API_HEADERS)
        require(input_items.status_code == 200, f"expected response input items, got {input_items.status_code}")
        deleted = http.delete(f"/openai/v1/responses/{response_id}", headers=API_HEADERS)
        require(
            deleted.status_code == 200
            and deleted.json() == {"id": response_id, "object": "response.deleted", "deleted": True},
            "expected response deletion",
        )
        streamed_response = http.post(
            "/openai/v1/responses",
            headers=API_HEADERS,
            json={"model": "gpt-demo", "input": "Stream briefly", "stream": True},
        )
        require(streamed_response.status_code == 200, f"expected Responses stream, got {streamed_response.status_code}")
        require("event: response.completed" in streamed_response.text, "expected Responses completion event")


def smoke_embeddings() -> None:
    with client() as http:
        first = http.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "determinism check"})
        second = http.post(EMBEDDINGS_PATH, headers=API_HEADERS, json={"input": "determinism check"})
    require(first.status_code == 200, f"expected 200 embeddings, got {first.status_code}: {first.text}")
    require(
        first.json()["data"][0]["embedding"] == second.json()["data"][0]["embedding"],
        "expected deterministic embeddings for identical input",
    )
    require(len(first.json()["data"][0]["embedding"]) == 256, "expected 256-dimension vector")


def smoke_model_inference() -> None:
    with client() as http:
        response = http.post(
            "/models/chat/completions?api-version=2024-05-01-preview",
            headers=API_HEADERS,
            json={"model": "gpt-demo", "messages": [{"role": "user", "content": "hello"}]},
        )
    require(response.status_code == 200, f"expected model-inference chat, got {response.status_code}: {response.text}")
    require(response.json()["model"] == "gpt-demo", "expected deployment name in model-inference response")


def smoke_streaming() -> None:
    response = chat("Stream a short reply.", stream=True)
    require(response.status_code == 200, f"expected 200 stream, got {response.status_code}: {response.text}")
    require("data:" in response.text, f"expected SSE chunks, got: {response.text[:200]}")
    require(response.text.rstrip().endswith("data: [DONE]"), "expected SSE stream to finish with [DONE]")


def smoke_management() -> None:
    with client() as http:
        denied = http.get("/foundry/management/status")
        require(denied.status_code == 401, f"expected 401 without admin key, got {denied.status_code}")
        status = http.get("/foundry/management/status", headers=ADMIN_HEADERS)
        require(status.status_code == 200, f"expected 200 status, got {status.status_code}")
        deployments = http.get("/foundry/management/deployments", headers=ADMIN_HEADERS).json()["deployments"]
        require(len(deployments) == 3, f"expected 3 deployments, got {len(deployments)}")


def smoke_tools_and_conversations() -> None:
    """The v1 inputs decided without a model: a forced tool call, JSON output, a conversation, the project endpoint."""
    tool = {"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}
    with client() as http:
        called = http.post(
            "/api/projects/demo/openai/v1/chat/completions",
            headers=API_HEADERS,
            json={
                "model": "gpt-nofilter",
                "messages": [{"role": "user", "content": "weather?"}],
                "tools": [tool],
                "tool_choice": "required",
            },
        )
        require(called.status_code == 200, f"expected a tool call, got {called.status_code}: {called.text}")
        choice = called.json()["choices"][0]
        require(choice["finish_reason"] == "tool_calls", f"expected finish_reason tool_calls, got {choice}")
        require(choice["message"]["tool_calls"][0]["function"]["name"] == "get_weather", "expected get_weather")

        conversation = http.post("/api/projects/demo/openai/v1/conversations", headers=API_HEADERS, json={})
        require(conversation.status_code == 200, f"expected a conversation, got {conversation.status_code}")
        conversation_id = conversation.json()["id"]
        for turn in ("first", "second"):
            answered = http.post(
                "/openai/v1/responses",
                headers=API_HEADERS,
                json={"model": "gpt-nofilter", "conversation": conversation_id, "input": turn},
            )
            require(answered.status_code == 200, f"expected a response, got {answered.status_code}: {answered.text}")
        items = http.get(f"/api/projects/demo/openai/v1/conversations/{conversation_id}/items", headers=API_HEADERS)
        require(len(items.json()["data"]) == 4, f"expected 4 conversation items, got {items.text}")
        structured = http.post(
            "/openai/v1/responses",
            headers=API_HEADERS,
            json={"model": "gpt-nofilter", "input": "json", "text": {"format": {"type": "json_object"}}},
        )
        require(structured.json()["output_text"].startswith("{"), f"expected JSON output, got {structured.text}")
        reasoned = http.post(
            "/openai/v1/responses",
            headers=API_HEADERS,
            json={
                "model": "gpt-nofilter",
                "input": "ping",
                "max_output_tokens": 256,
                "reasoning": {"effort": "low"},
            },
        )
        require(reasoned.status_code == 200, f"expected a reasoning response, got {reasoned.text}")
        kinds = [item["type"] for item in reasoned.json()["output"]]
        require(kinds == ["reasoning", "message"], f"expected reasoning then a message, got {kinds}")


def smoke_console_and_request_log() -> None:
    with client() as http:
        for name in ("", "console.css", "console.js"):
            served = http.get(f"/foundry/console/{name}")
            require(
                served.status_code == 200, f"expected the console's {name or 'index.html'}, got {served.status_code}"
            )
        denied = http.get("/foundry/management/requests")
        require(denied.status_code == 401, f"expected 401 without admin key, got {denied.status_code}")
        log = http.get("/foundry/management/requests?limit=1000", headers=ADMIN_HEADERS)
        require(log.status_code == 200, f"expected the request log, got {log.status_code}: {log.text}")
        operations = {row["operation"] for row in log.json()["requests"]}
        require(
            operations >= {"chat.completions", "embeddings", "responses"},
            f"expected every operation in the request log, got {sorted(operations)}",
        )
        require("gpt-demo" in log.json()["summary"], f"expected gpt-demo in the summary, got {log.json()['summary']}")


def smoke_reasoning_model() -> None:
    """A deployment of a listed reasoning model refuses what that model refuses; one of another model does not."""
    path = "/foundry/management/deployments/smoke-reasoning"
    with client() as http:
        created = http.put(path, headers=ADMIN_HEADERS, json={"model": "gpt-6.1-terra", "content_filter": None})
        require(created.status_code in (200, 201), f"expected a deployment, got {created.status_code}: {created.text}")
        try:
            # The model is named on an answer and on no refusal.
            for model, expected, named in (
                ("smoke-reasoning", 400, None),
                ("gpt-demo", 200, "gpt-4o-mini-2024-07-18"),
            ):
                answer = http.post(
                    "/openai/v1/responses",
                    headers=API_HEADERS,
                    json={"model": model, "input": "Return pong.", "temperature": 0.2},
                )
                require(answer.status_code == expected, f"{model}: expected {expected}, got {answer.status_code}")
                served = answer.headers.get("x-ms-served-model")
                require(served == named, f"{model}: expected served model {named}, got {served}")
            asked = http.post(
                "/openai/v1/responses",
                headers=API_HEADERS,
                json={"model": "smoke-reasoning", "input": "Is 221 prime?"},
            )
            served = asked.headers.get("x-ms-served-model")
            require(served == "gpt-6.1-terra-2026-10-26", f"expected the served model's header, got {served}")
            asked = asked.json()
            kinds = [item["type"] for item in asked["output"]]
            require(
                (asked["reasoning"]["effort"], kinds) == ("medium", ["reasoning", "message"]),
                f"expected the default effort to be spent on a question, got {asked['reasoning']} and {kinds}",
            )
            refused = http.post(
                "/openai/v1/chat/completions",
                headers=API_HEADERS,
                json={"model": "smoke-reasoning", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8},
            )
            code = refused.json()["error"]["code"]
            require((refused.status_code, code) == (400, "unsupported_parameter"), f"unexpected reply: {refused.text}")
        finally:
            http.delete(path, headers=ADMIN_HEADERS)


def smoke_request_limit() -> None:
    """Ten requests a minute: a burst of eleven is answered, as live did, and the twelfth waits."""
    path = "/foundry/management/deployments/smoke-limited"
    limited = {"model": "gpt-4o-mini", "content_filter": None, "requests_per_minute": 10}
    with client() as http:
        created = http.put(path, headers=ADMIN_HEADERS, json=limited)
        require(created.status_code in (200, 201), f"expected a deployment, got {created.status_code}: {created.text}")
        try:
            body = {"model": "smoke-limited", "messages": [{"role": "user", "content": "hi"}]}
            answers = [http.post("/openai/v1/chat/completions", headers=API_HEADERS, json=body) for _ in range(12)]
            statuses = [answer.status_code for answer in answers]
            require(statuses == [200] * 11 + [429], f"expected eleven answers and a 429, got {statuses}")
            refused = answers[-1].headers
            found = (refused["retry-after"], refused["x-ratelimit-remaining-requests"])
            require(found == ("6", "-1"), f"expected Retry-After 6 and -1 remaining, got {found}")
        finally:
            http.delete(path, headers=ADMIN_HEADERS)


def smoke_token_limit() -> None:
    """A request is charged an estimate of its prompt when it arrives, and one that does not fit is refused unrun."""
    path = "/foundry/management/deployments/smoke-tokens"
    limited = {"model": "gpt-4o-mini", "content_filter": None, "tokens_per_minute": 100}
    with client() as http:
        created = http.put(path, headers=ADMIN_HEADERS, json=limited)
        require(created.status_code in (200, 201), f"expected a deployment, got {created.status_code}: {created.text}")
        try:

            def ask(text):
                body = {"model": "smoke-tokens", "messages": [{"role": "user", "content": text}]}
                return http.post("/openai/v1/chat/completions", headers=API_HEADERS, json=body)

            # Twelve characters are three tokens, and chat is charged eight more.
            first = ask("twelve chars")
            found = (first.status_code, first.headers["x-ratelimit-remaining-tokens"])
            require(found == (200, "89"), f"expected an answer with 89 tokens left, got {found}")
            too_big = ask("x" * 400)
            found = (too_big.status_code, too_big.headers["x-ratelimit-remaining-tokens"])
            require(found == (429, "0"), f"expected a 429 reporting 0 tokens left, got {found}")
            after = ask("twelve chars")
            found = (after.status_code, after.headers["x-ratelimit-remaining-tokens"])
            require(found == (200, "78"), f"expected the refusal to cost nothing, got {found}")
        finally:
            http.delete(path, headers=ADMIN_HEADERS)


def main() -> int:
    retry_call(check_health)
    smoke_root_hint()
    smoke_auth()
    payload = smoke_chat()
    smoke_api_version_required()
    smoke_v1()
    smoke_embeddings()
    smoke_model_inference()
    smoke_streaming()
    smoke_management()
    smoke_tools_and_conversations()
    smoke_console_and_request_log()
    smoke_reasoning_model()
    smoke_request_limit()
    smoke_token_limit()

    print("foundry core smoke passed")
    print("- root hint, health, startup reachable")
    print("- missing/invalid api-key: 401")
    print(f"- azure chat completion total_tokens: {payload['usage']['total_tokens']}")
    print("- api-version enforced on deployment-scoped surface")
    print("- v1 chat/models/responses, lifecycle, and text streaming OK")
    print("- embeddings deterministic, 256 dimensions")
    print("- model-inference chat uses deployment identity")
    print("- SSE streaming with [DONE]")
    print("- management surface admin-gated")
    print("- tool call, conversation, JSON output and the project endpoint OK")
    print("- console served; request log lists chat, embeddings and responses")
    print("- a reasoning model's deployment refuses temperature and chat max_tokens, and reasons by default")
    print("- a spent request limit answers 429 with Retry-After for one request")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
