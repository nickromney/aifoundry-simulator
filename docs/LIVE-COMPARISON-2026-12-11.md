# Comparison with a live Foundry resource, 11 December 2026

What a real Microsoft Foundry resource showed, next to what this simulator and
its [console](CONSOLE.md) do. Items marked fixed were changed in the
simulator afterwards.

**Sources.** The live resource is an `AIServices` S0 account in Sweden Central
with one project and three deployments (`gpt-6.1-terra`, `gpt-5.6-luna`,
`text-embedding-3-small`). It was read in two ways, without changing anything:
Azure Resource Manager `GET` calls (`2025-10-01-preview`) and Azure Monitor, and
the signed-in portal at `ai.azure.com/nextgen`. The simulator side was run
locally from `examples/foundry.json`.

Two model replies recorded on 5 and 8 December 2026, while the same resource
name was in use, fill in part of the Responses contract
([below](#what-the-recorded-replies-show)).

Later the same day, about 45 small calls were made to `gpt-6.1-terra` through an
existing gateway route ([LIVE-CAPTURE.md](LIVE-CAPTURE.md)).

**Not covered.** *Superseded: chat completions, embeddings and v1 errors were
recorded later the same day ([second recording](#second-recording-chat-completions-embeddings-and-auth)).*
When this page was first written, chat completions, embeddings and role
failures had not been recorded. The portal account had no data-plane role, so the playground could be
seen but not used, and agent pages were locked.

## Console against portal

The page grouping is right and the simulator-only pages are clearly separated.
Inside the pages, the console is an operator tool with Foundry's page names, not
a likeness of the portal.

| Page | Portal | Console | Match |
| --- | --- | --- | --- |
| Navigation | Build and Manage are top-bar areas, each with its own side menu. Build: Home, Catalog, Create, Observe, Improve. Manage: Fleet, Cost, Operations, Compliance, Quota, Gateways, Resource details, Project details | One side menu with Build and Manage as headings | Partial |
| Home | Project endpoint, Azure OpenAI endpoint, key status | Endpoints and counts | Good |
| Models list | Name, Model, Version, Get code, Deployment status, Policy, Deployment type, Created on, Created by | Name, Model, Kind, SKU, Version, Content filter, TPM, RPM, Semantic cache | Partial |
| Deployment tabs | Playground (opens first), Details, Monitor, Evaluation | Details (opens first), Playground, Monitor | Good |
| Details | Endpoint is `/openai/v1/responses`. Provisioning state, spillover, priority processing, created and modified, TPM and RPM, lifecycle status, retirement date, guardrail | Endpoints are the two chat completions routes. Model, version, kind, SKU, upgrade policy, limits, filter | Partial |
| Edit | Deployment type, model version settings, one TPM slider (10,000 of 100,000), guardrail. RPM cannot be set | TPM and RPM are separate free numbers | Differs |
| Playground | Instructions, max completion tokens, reasoning effort, tools, knowledge, memory, guardrail. Sample code calls Responses with Entra ID | Message box, example prompts, response headers. Calls chat completions with an API key | Weak |
| Deployment Monitor | Requests, total, input and output tokens, cost; charts for tokens, requests, time to first byte, time to last byte; 1 day, 7 days, 1 month | Requests, succeeded, failed, total tokens, p50, p95, cache hit rate; a list of requests | Partial |
| Guardrails | Table of policies with Applied to. Each control has a risk, an intervention point (user input, output) and an action (annotate, block). Blocklists are a separate tab | One card per filter with category thresholds and two switches, edited as JSON | Weak |
| Operations | Model requests, total tokens; Invocations, Tokens, Errors and Latency charts; error rate and average duration per model | Outcomes, tokens and latency charts; per-deployment table and request list | Good |
| Quota | Share of a subscription quota per model, region and deployment type: "10K/100K TPM", plus rate limiting % | Use of each deployment's current 60-second window | Differs: same name, different thing |

The per-request list, outcomes and cache columns have no portal equivalent on
these pages. They are useful and worth keeping.

## Simulator behaviour that differs from the live service

In priority order.

1. **`reasoning` was refused (fixed).** `/openai/v1/responses` with
   `"reasoning": {"effort": "low"}` returned 400 `parameter_not_supported`, and so
   did `reasoning_effort` on chat completions. Both live chat deployments are
   reasoning models, the portal playground offers reasoning effort as one of its
   two parameters, and a gateway that sets it could not use the simulator as
   a backend.
2. **A reasoning reply has a shape the simulator never produced (fixed when an
   effort is sent).** A live reply
   recorded on 5 December 2026, capped at 16 tokens, was a 200 with `status:
   "incomplete"`, a single `reasoning` output item, no text, and all 16 output
   tokens counted as `reasoning_tokens`. It reported `temperature: 1`, `top_p:
   0.98` and `reasoning.effort: "medium"` without being asked. Another, to a
   one-word prompt, reported the same effort but spent no reasoning tokens and had
   no reasoning item. A deployment of that model now has the same default
   (see below); any other still reasons only when the request names an effort.
   The simulator reports `null` for a temperature or `top_p` that was not sent.
3. **The RPM ratio in [RATE-LIMITS.md](RATE-LIMITS.md) was incomplete (fixed).**
   It said Azure gives 6 RPM per 1,000 TPM. That holds for the embeddings
   deployment, but both chat deployments get 1. The ratio depends on the model.
4. **Request windows are not always 60 seconds (fixed).** `text-embedding-3-small`
   on Global Standard is limited to 1 request per **10** seconds at capacity 1,
   with tokens still per 60. The simulator had one fixed 60-second window for both;
   `request_window_seconds` now sets a shorter one for requests.
5. **The default guardrail is `Microsoft.DefaultV2`.** It blocks protected
   material in text and annotates protected material in code, on output. The
   simulator's integrated filter has neither, only the standalone
   `text:detectProtectedMaterial` call. Azure also sets `blocking` per control
   and per direction; the simulator has one `output_filter` switch.
6. **The default guardrail is applied to the embeddings deployment too.** The
   example config turns filtering off for its embeddings deployment.

Metric names: live calls are recorded as `OperationName: create_response`,
`StreamType: Non-Streaming`, with separate `InputTokens` and `OutputTokens`. The
request log uses `responses`, a boolean, and only a total.

## What the recorded replies show

All went through API Management to the project's `/openai/v1/responses`, so some
fields may belong to the project endpoint rather than the account endpoint the
simulator copies. `tests/test_live_replies.py` holds the simulator to these
replies and lists the body fields it leaves out. Of the headers it compares
only the request-limit ones.

Confirmed, with no change needed:

- the order of stream events, with the reasoning item opened and closed before
  the message;
- a reasoning item's shape, and an `incomplete` reply with no message when
  reasoning spends the cap;
- function calls and structured output, streamed and not;
- an estimate of four characters per token, which Azure's limiter also uses.

Changed to match:

| Case | Live | Simulator before |
| --- | --- | --- |
| Blocked prompt, streaming | 200, a streamed refusal, `response.incomplete` | 400 |
| Blocked prompt | 400 with the verdict in `error.content_filters` and `innererror.code: "ContentFiltered"` | 400 with `code` and `message` only |
| Spent limit | 429 `rate_limit_exceeded`, `type: "error"` | 429 with code `429` |
| `content_filters` while streaming | `null` until the last event | Filled in from the first |
| `temperature` on a reasoning model | 400 `Unsupported parameter`, with a null code | Accepted |
| `max_tokens` on Responses | 400 `unknown_parameter` | 400 `parameter_not_supported` |
| Effort `minimal` | 400 `unsupported_value` for this model | Accepted |
| `reasoning.summary: "auto"` | Accepted and reported as `detailed`; the summary was empty for a short prompt | Refused by name |
| Reasoning when no effort is sent | Default `medium`; easy prompts spent nothing | None |
| `Retry-After` for the request limit | Seconds until one request is given back (6, at 10 a minute) | Seconds until the window ends |
| Request that would exceed the token limit | Refused before it runs, on the estimate, with `x-ratelimit-remaining-tokens: 0` | Answered; the next one is refused |
| What a request costs its token limit | A quarter of the prompt's characters, on arrival; nothing for tools, a schema or the answer | The `usage` total, after the answer |

| `x-ms-served-model` | On every 200, never on a refusal: the model and its version | Not sent |
| Fields the request left out | `temperature: 1`, `top_p: 0.98`, `service_tier: "default"`, `text.verbosity: "medium"`, `background: false`, `top_logprobs: 0`, `tool_choice: "auto"` with or without tools | `null` for the first two, `tool_choice: "none"` without tools, the rest left out |

`x-ms-served-model` is sent when the model's version is known: the deployment
sets `model_version`, or its model is listed in `app/model_rules.py`. The
sampling defaults are that model's and are reported for a listed model only; the
other fields are the API's and every deployment's reply has them.

The limiter now gives requests back one at a time instead of reopening a fixed
window, so that `Retry-After` is true of it
([RATE-LIMITS.md](RATE-LIMITS.md), [ADR 0004](adr/0004-deployment-rate-limits.md)).
The five rows before it are the model's rules, not the API's. `app/model_rules.py` lists
them by model name, with `gpt-6.1-terra` the only entry, and applies them to a
deployment whose `model` is listed. Any other deployment is as it was, so the
example config's `gpt-4o-mini` deployments still take a temperature and every
effort, and still answer `max_tokens` on Responses with
`parameter_not_supported` (live would say `unknown_parameter` for any model, but
only the reasoning model was recorded). `top_p` was not recorded and is still
taken. Only `"auto"` is taken for a summary.

The default effort is always reported. Whether it is spent is the simulator's
own rule, fitted to the recordings: the live model spent nothing on "Return
pong." or on a request it answered with a function call, and reasoned about
every question, so the default spends its tokens (128 for `medium`) when the last
user message contains a `?` and no tool is called. A real model decides for
itself, and an effort the request names is still always spent: live spent
nothing on "Return pong." even at `max`, where the simulator spends the cap.
With that rule the tests replay each recorded Responses request as it was sent, where
they used to add the effort the live model had chosen.

Still different:

| Case | Live | Simulator |
| --- | --- | --- |
| `Retry-After` and `x-ratelimit-reset-tokens` for the token limit | 30 and 0 | Both the seconds until the token window ends |
| Effort `max` | 400 `invalid_payload`, though the same endpoint lists `max` as supported | Accepted (see below) |
| An effort nobody knows (`huge`) | 400 `invalid_payload`, from the project endpoint's own check | 400 with the same `type` and `param`, no code, the simulator's wording |
| Service headers | `openai-processing-ms` (on the project endpoint), `apim-request-id` and others; no `x-ms-error-code` | `x-request-id` and `x-ms-region`, `x-ms-served-model` as below, and since 17 December `apim-request-id` and `x-ms-client-request-id`, each on the replies that had it live |
| Fields only live reports | `access_programs`, `prompt_cache_retention`, `tool_usage`, and `agent_reference` through a project | Left out |
| `service_tier` while streaming | `auto` until the last event, then `default` | The served tier throughout |

## Second recording: chat completions, embeddings and auth

Recorded the same day through a temporary gateway API to the account's
`/openai/v1` routes, deleted afterwards. `tests/test_live_v1_replies.py` holds the
simulator to these replies.

Confirmed, with no change needed:

- a role failure is 401 `PermissionDenied`, naming the principal and the data
  action, as `app/auth.py` guessed;
- chat refuses a blocked prompt with a 400 even when streaming, unlike Responses;
- chat reasoning counts towards `max_completion_tokens`; a cut reply has empty
  content and `finish_reason: "length"`;
- chat does not take effort `max`; the live list is `none` to `xhigh`. On a
  reasoning model's deployment the simulator now refuses `max` on chat in the
  shape recorded for `minimal`, which is inferred: `max` on chat was not recorded;
- embeddings' body, apart from the `id` below.

Changed to match:

| Case | Live | Simulator before |
| --- | --- | --- |
| Unknown deployment on a v1 route | 404 `DeploymentNotFound`, with `type` except on embeddings, no `x-ms-error-code` | 404 `model_not_found` |
| Chat 429 on v1 | `type: too_many_requests`, `code: rate_limit_exceeded`, `param: null` | Code `429` |
| Chat message and usage | `refusal: null` and `annotations: []`; usage always has `completion_tokens_details` and `prompt_tokens_details` | Neither; details only with an effort |
| Chat stream | The prompt's verdict alone first, with no id; each choice has `logprobs` and `content_filter_results`; the role, a call's id and its name in one opening delta | Role and call in separate chunks; no verdict chunk |
| Chat reply with nothing in it | `content_filter_results: {}` | Every category |
| Chat block message | Ends with the fwlink | Ended at "documentation." |
| No credential | The wording in `errors.unauthorized` | Told the caller which header to use |
| Embeddings | No `id` | `embd-…` |
| `max_tokens` on chat | 400 `unsupported_parameter`, pointing at `max_completion_tokens` | Accepted |
| `temperature` other than 1 on chat | 400 `unsupported_value` | Accepted |
| Effort `minimal` on chat | 400 `unsupported_value`, listing `none` to `xhigh` | Accepted |
| What a chat request costs its token limit | A quarter of the prompt's characters and 8 more, on arrival | The `usage` total, after the answer |
| What an embeddings request costs | A quarter of its input's characters: 1, then 2 and 2 | The `usage` total |
| Function tools with a reasoning effort on chat | 400, `param: reasoning_effort`: use Responses or effort `none` | Answered |
| 429 headers on chat | `x-ratelimit-remaining-requests: -1`, `reset-requests` 65, `Retry-After` 6 | Remaining 0, reset and `Retry-After` the window's end |
| Embeddings rate headers | Token limit and remaining only | All the request and token headers, when limited |

The 429's reset is 66 in a test, where the clock stands still; live's ten
requests took a second. The four rows before those two are also the model's rules (`app/model_rules.py`), applied to the
deployment-scoped and v1 chat routes of a listed model's deployment. The Model
Inference route was not recorded and is unchanged. Tools sent with no effort
are refused too, as recorded, because the model's default effort is `medium`.

Still different:

| Case | Live | Simulator |
| --- | --- | --- |
| Effort `max` on Responses | Accepted on the account endpoint, refused with `invalid_payload` through the project | Accepted on both |
| Protected material | Checked per streamed piece and on the reply | Not simulated |
| Embeddings request limit | Listed as one request per 10 seconds; two calls inside 10 seconds both answered | The second is refused |

Effort `max` stays accepted on purpose. The simulator serves
`/api/projects/{project}/openai/v1/...` by rewriting the path to `/openai/v1/...`
before routing (`app/main.py`), so both paths run the account endpoint's code.
(Superseded 12 December 2026: the rewrite now records that a project prefix was
used, and only the three recorded project errors are mapped from it; see
docs/MODEL-SERVING.md.) Refusing `max` for the project
path alone would mean carrying that through to the Responses checks for one
case, where the project's reply contradicts its own list of supported values.

The account endpoint's Responses reply adds `frequency_penalty`,
`presence_penalty`, `max_tool_calls`, `moderation`, `prompt_cache_key`,
`safety_identifier`, `user`, `store` and `previous_response_id`, and leaves out
`agent_reference` and each item's `response_id`. So the simulator, which copies
the account endpoint, is right to send `store` and `previous_response_id`. It
now sends the other seven too, with the values recorded: `0.0` for the two
penalties and `null` for the rest. The project's streams have them as well.

Chat still differs in three body fields that were left alone: live always
reports `service_tier: "default"` (the simulator only a tier the request names,
because a default would have to enter the pinned semantic-cache key),
`system_fingerprint: null`, and a `model` that is the model's name with its
version where the simulator sends the deployment's name.

## Third recording: a guardrail and a blocklist

The subscription's Azure Policy allowlist refused the guardrail and blocklist
types at first. Its owner added them for the capture, created both attached to no
deployment, read them back with Resource Manager and deleted them, then took the
types off the allowlist again. `tests/test_live_guardrails.py` holds the
simulator's content filters and blocklists to them through a translation, because
the simulator keeps the config file's flat shape (ADR 0002).

What the guardrail (`raiPolicies`) holds:

- one `contentFilters` entry per control and source (`Prompt` or `Completion`),
  each with `enabled`, `blocking` and `action` (`NONE` throughout); the four harm
  categories add `severityThreshold` (`Low`, `Medium`, `High`), the others have
  none;
- harm categories are spelt `Hate`, `Sexual`, `Violence` and `Selfharm`; the
  others `Jailbreak`, `Indirect Attack`, `Protected Material Text` and
  `Protected Material Code`;
- `blocking: false` is the portal's annotate: detected and reported, not blocked;
- `customBlocklists` entries each name a list, a source and `blocking`;
- `basePolicyName` and `mode` (`Blocking`).

A blocklist has `description` and `acsVersion: 0`; an item has `pattern` and
`isRegex`. Getting a single item answered 400 with no body on three API
versions, for an item that existed and one that did not; listing items works. A
missing guardrail or blocklist is 404 `NotFound`.

How the simulator's content filter holds it, since the fields added after this
recording:

| Live control | Simulator |
| --- | --- |
| A threshold for prompt and another for completion | `categories` and `output_categories` |
| Annotate a harm category | `off`, which reports the severity and never blocks |
| Annotate jailbreaks | `prompt_shield_blocking: false` |
| A blocklist on the completion | `output_blocklists` |
| A blocklist that annotates | `annotate_blocklists`, on both sides |
| Indirect attack, protected material | Not detected, so there is nothing to annotate or block |
| `mode`, `action`, `basePolicyName` | None; the built-in `default` filter stands for `Microsoft.DefaultV2` |

## Still to capture from the live service

[LIVE-CAPTURE.md](LIVE-CAPTURE.md#still-unrecorded) lists them. All but one need a
temporary change to the resource or the gateway.

## Suggested order

1. Done: accept `reasoning` and `reasoning_effort`, and emit reasoning items and
   token counts.
2. Done: correct the RPM ratio in the docs, and allow a request window other than
   60 seconds.
3. Done: record live replies and hold the simulator to them in tests, for
   Responses, chat completions, embeddings and the v1 errors.
4. Done: token limits charge and refuse on an estimate, as Azure does.
   [ADR 0004](adr/0004-deployment-rate-limits.md) is amended.
5. Console: show the Responses endpoint and use it in the playground with
   instructions and reasoning effort; split input and output tokens; list
   guardrail controls by risk, intervention point and action; rename Quota or add
   the allocation view.

Copying the portal's catalogue, agents, cost, compliance and evaluation pages is
not suggested: the simulator has nothing behind them.
