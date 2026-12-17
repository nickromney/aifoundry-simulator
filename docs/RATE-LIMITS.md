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
next request. The shipped example configs give `gpt-demo` 1,000,000 TPM and 6,000
RPM, and `text-embedding-demo` 1,000,000 TPM, so their answers carry the headers
below as every live deployment's do. Those numbers are not a quota Azure would
give you: they are high enough that ordinary tests never meet them. `gpt-nofilter`
has no limit. Use it, or your own deployment, for a load test.

Azure derives RPM from TPM, at a ratio that depends on the model. On a live
resource in December 2026, `gpt-6.1-terra` and `gpt-5.6-luna` got 1 RPM per
1,000 TPM, and `text-embedding-3-small` got 6. The simulator does not derive one
from the other: set `requests_per_minute` yourself if you want it.

Requests are given back one at a time, as a live deployment gave them back:
10 RPM is one request every 6 seconds, and a request is admitted while less than
10 are owed. Azure also
lets some deployments owe less than a minute's worth: that embeddings deployment
is listed with its 6 RPM as 1 request every 10 seconds. Set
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
seconds is refused. Tokens always renew together, every 60 seconds.

## What a caller sees

Every answer from a limited deployment, including a 4xx from request
validation, carries the headers for the limits it declares:

| Header | Value |
| --- | --- |
| `x-ratelimit-limit-requests` | Requests that can be owed at once: `requests_per_minute`, unless the window is shorter than a minute |
| `x-ratelimit-remaining-requests` | The limit less what is owed, to the nearest whole request: `0` or `-1` around a 429 from the request limit, lower after a lowered limit (below) |
| `x-ratelimit-limit-tokens` | `tokens_per_minute` |
| `x-ratelimit-remaining-tokens` | Tokens left in the window; `0` on a 429 from the token limit |
| `x-ratelimit-reset-requests` | Whole seconds, rounded down, until every request has been given back, when `requests_per_minute` is set |
| `x-ratelimit-reset-tokens` | Seconds until the token window ends, when `tokens_per_minute` is set |
| `x-ratelimit-renewalperiod-requests`, `x-ratelimit-renewalperiod-tokens` | Length of each window in seconds |

These are the values live deployments sent on 11 and 15 December 2026. With 10
RPM the first answer has 9 remaining and a reset of 6. A burst gets eleven
answers, because by the eleventh a part of the first request has been given back:
the eleventh reports `-1` remaining and a reset of 65, and so does the 429 that
the twelfth gets, with `Retry-After: 6`. The refused request is not counted. An
answer reports what was left when its request arrived.

An answered embeddings request carries only `x-ratelimit-limit-tokens` and
`x-ratelimit-remaining-tokens`, as live did, and nothing when only a request
limit is set. Its 429 on `/openai/v1/embeddings` was recorded on 15 December 2026:
code `RateLimitReached`, with the token headers only.

A refused request is a 429 with `Retry-After` (whole seconds, at least 1, until
one request is given back or the token window ends; the longer wait when both
limits are spent), `retry-after-ms`, `x-ms-error-code: 429` and:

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

The `/openai/deployments/` routes, embeddings included, keep the first form: their
live refusals are not recorded.

A deployment with no limits sends none of these headers. The simulator does not
make up a limit for it.

## How requests are counted

- **Requests.** An admitted request is owed, and one owed request is given
  back every `60 / requests_per_minute` seconds, continuously. A request is
  admitted while less than the limit is owed: `requests_per_minute`, or its share of
  `request_window_seconds`. So 10 RPM answers eleven in a burst and then one
  every 6 seconds. `tests/test_rate_limits.py` replays a live deployment's answers
  at 3 RPM, to the second. A limit changed by a deployment write applies to what is
  already owed, from the next request. Lowered below what is owed, it refuses every
  request until less than the new limit is owed, and the debt is kept, not cut to
  the new limit: 3 owed at 3 RPM and then a limit of 1 wait 120 seconds. Such a 429
  reports the limit less what is owed, unclamped (`-2` remaining, a reset of 180).
- **What counts.** A request counts when it is admitted: after authentication
  and deployment resolution, so a 401 or `DeploymentNotFound` is not counted,
  and a refused request is not counted either. An
  admitted request that then fails validation still counts as a request.
- **Token window.** One fixed 60-second window per deployment, opened by the
  first request after the previous one ended. All three route families (Azure
  OpenAI, Foundry v1, Model Inference) share a deployment's limits.
- **Tokens.** A request is charged when it arrives, for an estimate of its
  prompt, as a live deployment charged it: the characters of its `input`,
  `messages` and `instructions` text divided by four and rounded down, with the
  turns and answers of a `previous_response_id` or a conversation counted too. Chat adds
  4, and 4 for each message, 110 if it has tools, and a quarter of a
  `json_schema` format's JSON less 28. On Responses tools and a schema cost
  nothing, and the output limit and the answer cost nothing anywhere, so what
  `usage` then reports is not what was charged. A request whose estimate is
  more than the window has left is refused before it runs, and takes nothing;
  so is any request once nothing is left. A blocked prompt and a request that
  fails validation keep their charge. A semantic-cache hit is given its back.
- **Fault rules first.** A [fault rule](FAULTS-AND-RESET.md) that fires
  replaces the answer before the limiter runs, so an injected failure is not
  counted.

The estimate reproduces the charges recorded on 11 December 2026 for short plain
prompts: 3 tokens for "Return pong." on Responses, 16 for a 33-character chat
message, 1 then 2 and 2 for the three embeddings calls. On chat, live charged the
model's own count of the prompt. The simulator has no tokenizer, so the chat
additions are fitted to the recordings and come within 8 tokens of each one:
one to four messages, one tool, and small schemas. Larger tools and schemas were
not recorded. A live follow-up of 15 December 2026 was charged 979 tokens where
its own prompt alone is 3 and the turn before it was charged 975. Charging a
conversation's items the same way follows from that and was not recorded.

## What differs from Azure

The status code, `Retry-After` and header names are the contract. Admission
is **adapted**:

- The token estimate is the recorded one (a 37,200-character prompt took 9,300
  from the limit, though the model counted 6,006 tokens, and one twice as long
  was refused before it ran), applied beyond what was recorded as above.
- A live deployment answered a request that failed validation with no rate-limit
  headers at all, so it probably checks the body before the limiter. The
  simulator sends none either, but counts and charges such a request: see it
  under "Inspecting and clearing". Four kinds of 400 did have them, and do
  here: a blocked Responses prompt, a chat budget too small to answer in, an
  empty embeddings list and an empty string in one.
- Azure can throttle a burst before its limit is reached. The simulator does not.
- Live's `retry-after-ms` is exact (`17547` beside `Retry-After: 18`). The
  simulator's is the whole seconds.
- A lowered limit applies here from the next request. Live went on enforcing 3 a
  minute for the seven and a half minutes it was watched after a change to 1, though
  Resource Manager listed the new limit at once. What it does with requests already
  owed when the new limit arrives was not recorded.
- The 429 message is the simulator's own wording, except on v1 chat.
- Live sent `x-ratelimit-reset-tokens: 0` on every reply, a token 429 included,
  and a `Retry-After` of 30 on that 429. The simulator sends the seconds until
  the token window ends in both.
- Live did not count a 429 from the token limit against requests in its
  headers either, but what it does with repeated refusals was not recorded.
- There is no provisioned-throughput (PTU) behaviour and no quota shared
  between deployments of a model.

## Inspecting and clearing

`GET /foundry/management/rate-limits` (admin key) lists each limited
deployment with its limits, the tokens used in the current window and the
seconds until it ends, and the requests not yet given back
(`requests_used`) with the seconds until all of them are
(`request_window_resets_in_seconds`). `POST /foundry/management/reset`
empties them all.

These limits are the deployment's own quota. A gateway's per-subscription or
per-key token limits (`llm-token-limit`, `azure-openai-token-limit`) are the
sibling APIM simulator's job; the two compose
([examples/apim-integration](../examples/apim-integration/README.md)).
