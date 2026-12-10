# Deployment rate limits

Azure OpenAI gives each deployment a tokens-per-minute (TPM) quota and a
requests-per-minute (RPM) limit, and answers 429 with `Retry-After` when one
is spent. A deployment here can declare either or both, so a client's
backoff, or a gateway's retry, circuit-breaker and backend-pool policies, can
be exercised against a backend that throttles for a reason
([ADR 0004](adr/0004-deployment-rate-limits.md)).

```json
{
  "name": "gpt-demo",
  "model": "gpt-4o-mini",
  "kind": "chat",
  "tokens_per_minute": 1000,
  "requests_per_minute": 6
}
```

Both fields are positive integers; omitted or `null` means unlimited. They
are ordinary deployment fields, so they can be set in the config file or with
`PUT /foundry/management/deployments/{name}`, and a write takes effect on the
next request. The shipped example configs set neither.

Azure derives RPM from TPM at 6 RPM per 1,000 TPM. The simulator does not
derive one from the other: set `requests_per_minute` yourself if you want it.

## What a caller sees

Every answer from a limited deployment, including a 4xx from request
validation, carries the headers for the limits it declares:

| Header | Value |
| --- | --- |
| `x-ratelimit-limit-requests` | `requests_per_minute` |
| `x-ratelimit-remaining-requests` | Requests left in the window |
| `x-ratelimit-limit-tokens` | `tokens_per_minute` |
| `x-ratelimit-remaining-tokens` | Tokens left in the window |
| `x-ratelimit-reset-requests` | Seconds until the window ends, when `requests_per_minute` is set |
| `x-ratelimit-reset-tokens` | Seconds until the window ends, when `tokens_per_minute` is set |

A refused request is a 429 with `Retry-After` (whole seconds until the window
ends, at least 1), `retry-after-ms`, `x-ms-error-code: 429` and:

```json
{
  "error": {
    "code": "429",
    "message": "Requests to this deployment have exceeded the token rate limit of its configured quota. Please retry after 42 seconds."
  }
}
```

A deployment with no limits sends none of these headers.

## How requests are counted

- **Window.** One fixed 60-second window per deployment, opened by the first
  request after the previous one ended. All three route families (Azure
  OpenAI, Foundry v1, Model Inference) share a deployment's window.
- **Requests.** A request counts when it is admitted: after authentication
  and deployment resolution, so a 401 or `DeploymentNotFound` is not counted,
  and a refused request is not counted either. An admitted request that then
  fails validation still counts as a request.
- **Tokens.** A request is admitted while at least one token is left. The
  `usage.total_tokens` its answer reports is charged afterwards, so the
  request that crosses the limit is answered and the next one is refused.
  Streamed answers are charged the same total. A semantic-cache hit is
  charged no tokens; an answer with no `usage` (a validation error, a
  content-filter refusal) is charged none.
- **Fault rules first.** A [fault rule](FAULTS-AND-RESET.md) that fires
  replaces the answer before the limiter runs, so an injected failure is not
  counted.

Token counts are the simulator's estimate (about four characters per token),
not a tokenizer's.

## What differs from Azure

The status code, `Retry-After` and header names are the contract. Admission
is **adapted**:

- Azure estimates a request's tokens when it arrives, from the prompt and
  `max_tokens`, and can refuse a single request that would exceed the quota.
  The simulator charges reported usage after the answer.
- Azure evaluates RPM over periods shorter than a minute, so a burst can be
  throttled before the minute's total is reached. The simulator uses one
  60-second window for both limits.
- The 429 message is the simulator's own wording.
- There is no provisioned-throughput (PTU) behaviour and no quota shared
  between deployments of a model.

## Inspecting and clearing

`GET /foundry/management/rate-limits` (admin key) lists each limited
deployment with its limits, the tokens and requests used in the current
window, and the seconds until it ends. `POST /foundry/management/reset`
empties every window.

These limits are the deployment's own quota. A gateway's per-subscription or
per-key token limits (`llm-token-limit`, `azure-openai-token-limit`) are the
sibling APIM simulator's job; the two compose
([examples/apim-integration](../examples/apim-integration/README.md)).
