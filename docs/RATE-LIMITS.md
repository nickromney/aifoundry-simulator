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

Both limits are positive integers; omitted or `null` means unlimited. They
are ordinary deployment fields, so they can be set in the config file or with
`PUT /foundry/management/deployments/{name}`, and a write takes effect on the
next request. The shipped example configs set neither.

Azure derives RPM from TPM, at a ratio that depends on the model. On a live
resource in December 2026, `gpt-6.1-terra` and `gpt-5.6-luna` got 1 RPM per
1,000 TPM, and `text-embedding-3-small` got 6. The simulator does not derive one
from the other: set `requests_per_minute` yourself if you want it.

Azure also renews some request limits more often than once a minute: that
embeddings deployment gets its 6 RPM as 1 request every 10 seconds. Set
`request_window_seconds` (1 to 60, default 60) to copy that:

```json
{
  "name": "text-embedding-demo",
  "model": "text-embedding-3-small",
  "kind": "embeddings",
  "tokens_per_minute": 1000,
  "requests_per_minute": 6,
  "request_window_seconds": 10
}
```

The limit must come to a whole number of requests per window, so 10 RPM every 10
seconds is refused. Tokens always renew every 60 seconds.

## What a caller sees

Every answer from a limited deployment, including a 4xx from request
validation, carries the headers for the limits it declares:

| Header | Value |
| --- | --- |
| `x-ratelimit-limit-requests` | Requests allowed per request window: `requests_per_minute`, unless the window is shorter than a minute |
| `x-ratelimit-remaining-requests` | Requests left in the window |
| `x-ratelimit-limit-tokens` | `tokens_per_minute` |
| `x-ratelimit-remaining-tokens` | Tokens left in the window |
| `x-ratelimit-reset-requests` | Seconds until the request window ends, when `requests_per_minute` is set |
| `x-ratelimit-reset-tokens` | Seconds until the token window ends, when `tokens_per_minute` is set |
| `x-ratelimit-renewalperiod-requests`, `x-ratelimit-renewalperiod-tokens` | Length of each window in seconds |

A refused request is a 429 with `Retry-After` (whole seconds until the window
that refused it ends, at least 1; the later one when both limits are spent), `retry-after-ms`, `x-ms-error-code: 429` and:

```json
{
  "error": {
    "code": "429",
    "message": "Requests to this deployment have exceeded the token rate limit of its configured quota. Please retry after 42 seconds."
  }
}
```

On Responses the error has the code, type and `additionalInfo.rate_limit_source`
a live deployment returned in December 2026, the simulator's own message, and no
`x-ms-error-code` header:

```json
{
  "error": {
    "code": "rate_limit_exceeded",
    "message": "Model deployment rate limit exceeded. Your requests have exceeded token rate limit. Please retry after 42 seconds.",
    "type": "error",
    "additionalInfo": {"rate_limit_source": "rapi"}
  }
}
```

On v1 chat completions the error has the type, code and null `param` a live
deployment returned on 11 December 2026, and no `x-ms-error-code` header. Live
also named the region after the model; the simulator leaves it out:

```json
{
  "error": {
    "message": "Your requests to gpt-demo for gpt-demo have exceeded request rate limit.",
    "type": "too_many_requests",
    "param": null,
    "code": "rate_limit_exceeded"
  }
}
```

Embeddings and the `/openai/deployments/` routes keep the first form: their live
refusals are not recorded.

A deployment with no limits sends none of these headers.

## How requests are counted

- **Windows.** One fixed window per limit and deployment, opened by the first
  request after the previous one ended: 60 seconds for tokens,
  `request_window_seconds` for requests. All three route families (Azure
  OpenAI, Foundry v1, Model Inference) share a deployment's windows.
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

- Azure estimates a request's tokens when it arrives and can refuse a single
  request that would exceed the quota. The simulator charges reported usage after
  the answer. On a live Responses deployment the estimate was the prompt's
  characters divided by four: a 37,200-character prompt took 9,300 from the
  limit, though the model counted 6,006 tokens, and one twice as long was refused
  before it ran. `max_output_tokens` was not counted.
- Azure gives requests back one at a time: with 10 a minute, `Retry-After` was 6
  seconds, not the rest of the minute. The simulator reopens the whole window at
  once.
- Azure can throttle a burst before its window's total is reached. The simulator
  admits requests until the window's count is spent.
- The 429 message is the simulator's own wording, except on v1 chat.
- Live sent `x-ratelimit-remaining-requests: -1` on a 429, and a
  `reset-requests` of 65 with a `Retry-After` of 6. The simulator sends 0 and the
  window's end in both.
- A live embeddings deployment listed as one request per 10 seconds answered two
  inside 10 seconds, and sent only the token limit headers.
- There is no provisioned-throughput (PTU) behaviour and no quota shared
  between deployments of a model.

## Inspecting and clearing

`GET /foundry/management/rate-limits` (admin key) lists each limited
deployment with its limits, the tokens and requests used in the current
windows, and the seconds until each ends. `POST /foundry/management/reset`
empties every window.

These limits are the deployment's own quota. A gateway's per-subscription or
per-key token limits (`llm-token-limit`, `azure-openai-token-limit`) are the
sibling APIM simulator's job; the two compose
([examples/apim-integration](../examples/apim-integration/README.md)).
