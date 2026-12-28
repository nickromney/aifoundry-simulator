# Will a passing test here work on Azure?

Partly. Code that calls the API, parses replies and handles errors is well tested
here. Anything that depends on a model's judgement is not. [SCOPE.md](SCOPE.md) is
the complete contract; this page is the summary to read first.

## The short answer

**You can mostly trust**, for the routes in the table below:

- Request validation, error status codes and error body shapes.
- Streaming framing, headers, and how your client parses a reply.
- Retry and back-off logic against a 429 with `Retry-After`.
- How your code reacts to a blocked prompt, a cut-off answer or a missing deployment.

**You cannot trust here:**

- Anything a model decides: the words, a tool call, a score, a similarity.
- Moderation. A wordlist and trigger tags decide here, not a classifier.
- Token counts and quota. `usage` is about a quarter of the characters. A billing
  test here is wrong.
- Any chat model other than `gpt-6.1-terra` and `gpt-5.6-luna`, and any region other
  than Sweden Central.

A green run means "my client speaks the wire format and handles the errors".
It does not mean "my prompts, thresholds, quotas or filters work".

## How we know

| Label | Meaning |
| --- | --- |
| **Recorded** | Replies from one live Foundry resource, kept in `tests/fixtures/` and replayed by a test |
| **Documented** | Taken from Microsoft's documentation. Never checked against a live resource |
| **Not checked** | No evidence either way in this repository |
| **Choice** | The simulator's own design. Azure does not do this |

[CONFORMANCE.md](../CONFORMANCE.md) holds every route to Microsoft's published API
specifications, operation by operation. It shows where the simulator departs from
the document, and where the live service was recorded departing from it too.

## Area by area

| Area | Simulator | Live Azure | For your tests | How we know |
| --- | --- | --- | --- | --- |
| Chat completions | Echoes the last user message. Text only. `n` above 1, `logprobs`, audio and images are refused. Reply `model` is the deployment name | A model answers. `model` was the model plus version (`gpt-6.1-terra-2026-10-26`). `system_fingerprint` was `null` | Shape and streaming: trust. Content: no. Do not assert `model` or `system_fingerprint` | Recorded, one model |
| Responses | Text only. Echo. Streaming event family, `store`, `previous_response_id`, item paging. Hosted tools, `background`, multimodal input refused. `user`, `safety_identifier`, `prompt_cache_key`, `truncation` and most `include` values are taken and change nothing ([list](MODEL-SERVING.md#smaller-v1-inputs)) | Same shapes. A project endpoint answers some errors in its own shape | Wire and lifecycle: trust. Hosted tools and background: you will not find them here | Recorded, account and one project |
| Embeddings | Feature-hash vectors, 256 dimensions by default. Similarity is lexical. Token-array input refused | A real model. `text-embedding-3-small` gave 1,536 dimensions | Shape: trust. Any similarity, threshold or ranking test here is wrong | Shape recorded. Vectors differ by design |
| Tools and structured output | A tool is called only when `tool_choice` names or requires one, or the prompt holds `[simulate:tool_call=name]`. A `json_schema` answer is the smallest value that fits | A model decides whether to call a tool and fills the fields | Schema acceptance and refusal: trust for `gpt-6.1-terra`. Which tool is called and what it is given: not tested here | Recorded, 102 probes, one model. Other models not checked |
| Reasoning and model rules | Only `gpt-6.1-terra` and `gpt-5.6-luna` carry rules. Any other model name (`gpt-4o-mini` in the example) takes every parameter. Each effort spends a fixed token count | The model decides how long to think. Each model refuses its own parameters | If your deployment is not one of those two, parameter errors will differ | Recorded for two models. Others not checked |
| Integrated content filter | Trigger tags (`[simulate:violence=6]`), mild wordlists, jailbreak phrases. Protected material and indirect attack are never detected. Harmful text that is not on a wordlist passes | Trained classifiers. The default guardrail also blocks protected material in text | Your handling of the 400, `finish_reason: content_filter` and annotations: trust. Whether text is blocked: no | 400 for a jailbreak recorded on chat and Responses. A harm-category block not recorded |
| Content Safety service | `text:analyze`, `text:shieldPrompt`, blocklists, same triggers and wordlists. Severities 0, 2, 4, 6. No image, groundedness or custom categories | A classifier service | Request and reply shapes: trust. Verdicts: no | One clean `text:analyze` recorded. Verdicts and `shieldPrompt` not recorded. Blocklist limits documented, their error code not checked |
| PII (Language) | Regex for email, phone, card (Luhn), US SSN, UK NI number, IPv4. Names only through `[simulate:pii=Person:Jane]`. No dates | Trained model. It found a date (`Now`) that is not found here | Redaction shape, masks, offsets and versions: trust. What is detected: no | Recorded 15 December, five versions |
| Rate limits | Per-deployment `tokens_per_minute` and `requests_per_minute`. 429 with `Retry-After` and `x-ratelimit-*`. A request is charged an estimate of its prompt on arrival | Same headers. A lowered limit was slow to apply. A burst gets one request more than the limit | Back-off and retry code: trust. Quota sizing, burst limits and timing after a quota change: no | Recorded at 10 RPM and 10,000 TPM. Deployment-route 429 body not recorded |
| Request ids | `apim-request-id` on every data-plane reply. `x-ms-client-request-id` on model routes, with the caller's own value or `Not-Set` | The same two headers on the same routes. A request that sent the second got its own value back, and the rest got `Not-Set` | Logging an id from a reply, and that your own id comes back: trust | Names recorded on 467 replies. A sent id recorded once, on account chat ([how we know they are Foundry's](#whose-headers-they-are)) |
| Auth | `api-key` or Bearer key. Opt-in Entra token checks with your own issuer and a flat role map. No RBAC inheritance, no token issuance | Entra and RBAC. Role and wrong-audience failures were recorded | Missing, wrong and disabled key paths: trust. Managed identity and role assignment: re-test | 401 shapes recorded. RBAC inheritance not checked |
| Versions and errors | `api-version` is required on deployment routes, Content Safety and Language. Unknown path, method or version is 404 `Resource not found`. A past date that was never released is accepted | Same 404s. The oldest served versions were found by probing | Do not use the simulator to learn which version Azure serves. Check the version list in the docs | Recorded for the oldest and future dates. Versions between not checked |
| Token counts | `usage` is about characters divided by four. A tool or schema adds nothing | The model's own count. One tool added 108 to 118 prompt tokens | Never assert `usage` numbers or cost | Recorded |
| Semantic cache | Inside the service, chat only. Headers `x-semantic-cache` and `age` | Not a Foundry deployment feature. It is an API Management policy with a vector store | Use it to test a gateway or cache logic. Distances and hit rates mean nothing | Documented by Microsoft. Simulator side is a Choice |
| State | Stored responses and conversations are in memory, with no expiry. Lost on restart and on reset | Stored by the service for a retention period | Do not test expiry or restart behaviour here | Item paging recorded. Retention not checked here |
| Projects and agents | `/api/projects/{project}/openai/v1/...` serves the same v1 API. Every project name reaches one resource. No agents | Projects, the Agent Service, memory and hosted agents | Project URL shape: trust. Anything agent-related: not here | Project errors recorded. Agents not checked |

## Not here at all

These return a 4xx or 404 here. A Foundry user may expect them.

- Images, vision input and audio, on chat, Responses and Content Safety.
- Hosted tools (file search, code interpreter, web search, computer use, MCP).
- The Agent Service: agents, hosted agents, workflows, memory stores.
- Files, batches, vector stores, evals, fine-tuning, realtime, the Anthropic Messages endpoint.
- `n` above 1, `logprobs`, background Responses, compaction, reasoning summaries.
- List calls `GET /openai/v1/chat/completions` and `GET /openai/v1/responses`.
- Content Safety groundedness and custom categories, and other Language kinds or async jobs.
- Model catalogue, real model hosting, provisioned throughput, quota shared between deployments.
- Entra token issuance and ARM. The `azapi` and `azurerm` providers do not work unchanged.
- Azure Monitor metrics and diagnostic logs.
- TLS, durable storage, any production use.

## Only here

Azure has nothing in this form:

- Fault injection: injected 429, 500, 503 and added delay, seeded ([FAULTS-AND-RESET.md](FAULTS-AND-RESET.md)).
- `POST /foundry/management/reset` to return to the config file.
- Simulation triggers: `[simulate:violence=6]`, `[simulate:jailbreak]`, `[simulate:tool_call=...]`,
  `[simulate:pii=...]`, `[simulate:protected-material]`.
- A semantic cache inside the service, with its stats, events and flush.
- A request log of the last 1,000 calls, without prompts or answers.
- The operator console at `/foundry/console/`. It is laid out like the portal but is not a copy.
- Runtime-writable deployments, filters and blocklists, one URL each, lost on restart.
- Response headers `x-semantic-cache`, `x-semantic-cache-score` and `x-foundry-injected-fault`.
- `GET /openapi.json`, which is the simulator's own route list.
- The `foundrysim` command line and a Terraform provider that targets the simulator.

## Known differences still open

Each was checked against the current code or a test.

- `system_fingerprint` is a fixed string here and `null` live. An APIM pairing
  test depends on the string.
- `model` in a reply is the deployment name here. A recorded live chat reply carried the
  model and version.
- `usage.prompt_tokens` ignores message framing, tools and schema, so it is lower than
  live for several messages or a tool call.
- A lowered rate limit applies at once here. Live had not applied 3 down to 1 after 459
  seconds. What a refusal reports then was not recorded.
- Token 429s: live sent `Retry-After: 30` and `x-ratelimit-reset-tokens: 0`. Here both are
  the seconds to the end of the window. Live `retry-after-ms` is exact. Here it is whole seconds.
- A request that fails validation is counted and charged here. Whether live counts one is not known: its 400 had no
  rate-limit headers, and has none here.
- A deployment with no configured limit sends no `x-ratelimit-*` headers. Every live deployment has a limit, and
  sent them on each model answer. The example config limits `gpt-demo` and `text-embedding-demo`, not `gpt-nofilter`.
- `x-ms-region` is always `local-simulator`. Live named a region. A refusal no recording covers has the headers of
  the nearest one that was ([which reply has which](#which-reply-has-which)).
- Four recorded requests are still answered differently on purpose. `STILL_DIFFERENT` in `scripts/live_replay.py`
  lists them with the reasons, and a test holds that each still differs:
  - `include` with `message.output_text.logprobs` is a 400 here: there are no log probabilities to send.
  - Chat with `logprobs: true` is a 400 here, for the same reason. `gpt-4o-mini` answered it with them.
  - `/models` chat with text for `stream` is a 422 here. Live took it, on `Mistral-Large-3`.
  - `/models` embeddings on a chat model is a 400 here. Live answered 200 with no body.
- A reasoning item is taken back when this simulator made it, among its last 10,000. Live took back four of its
  own, each under a minute old; whether it forgets one later, or after its response is deleted, is not known.
- How chat refuses depends on whose model the deployment serves, going by the `model` name. Three were recorded, one
  model each, and no two refuse alike:
  - An Azure OpenAI model (`gpt-`, `o1` and the like) refuses in OpenAI's words, and answers `/models` chat as it
    answers `/openai/v1`. Recorded on the account and `/models`, and used on the deployment route too.
  - `Mistral-Large-3` refuses a wrong value or an unknown field on `/models` with a 422. Every model of a publisher
    nobody recorded is treated as this one, a Llama for instance.
  - `Phi-4-mini-instruct`, and any model named `Phi-` and a number, takes a field it does not know on `/models`,
    reads `1` or `"true"` as a flag, and sends its 422 on the account as well.
- A blocked prompt on a chat model that does not reason has not been recorded on `/models`.
- A body that is not JSON is refused in live's shape, with this parser's account of what is wrong.
- A `truncation` of `auto` never cuts.
- Protected material and indirect attack are not detected. The simulator also adds a clear
  `indirect_attack` entry that a recorded live reply did not have.
- The severity Azure reports for a harm-category block was never recorded.
- PII dates are not found. `TextElements_v8` does not join Korean jamo or Indic conjuncts.
- Live answers the two list calls above. Here they are 404.
- Which version each route first served, between the dates probed, is not known.
- Other SDKs (`azure-ai-inference`, `azure-ai-projects`, Semantic Kernel, LangChain) are not tested.
  The official `openai` Python client is.

Detail: [live verification backlog](LIVE-VERIFICATION-BACKLOG-2026-12-12.md),
[RATE-LIMITS.md](RATE-LIMITS.md#what-differs-from-azure), [CONTENT-SAFETY.md](CONTENT-SAFETY.md),
[PII.md](PII.md), [MODEL-SERVING.md](MODEL-SERVING.md).

## What the live evidence covers

- **One account.** An `AIServices` S0 account in Sweden Central, one project, three
  deployments: `gpt-6.1-terra`, `gpt-5.6-luna` and `text-embedding-3-small`.
- **Dates.** Two Responses replies on 5 and 8 December 2026. About 45 chat, embeddings and
  error calls, Resource Manager reads and portal pages on 11 December. Schema, state, routes,
  versions, Language and token-charge probes on 15 December. Azure changes, so this is a snapshot.
- **Limits of the account.** 10 requests and 10,000 tokens a minute. Some calls went through
  a gateway.
- **One guardrail.** The default one, plus a temporary one and a blocklist read through Resource Manager.
- **Most schema work is one model.** `gpt-6.1-terra`. `gpt-5.6-luna` was added for a few parameters.

It does not cover other regions, other models (`gpt-4o`, `gpt-4.1` and the rest),
provisioned throughput, private networking, real RBAC, harmful-text verdicts, the Agent
Service or Azure Monitor logs. One account is not all of Azure. See
[LIVE-COMPARISON-2026-12-11.md](LIVE-COMPARISON-2026-12-11.md) and
[LIVE-CAPTURE.md](LIVE-CAPTURE.md) for method.

## Whose headers they are

The recordings came through an API Management gateway, so a header could have been the
gateway's. `apim-request-id` and `x-ms-client-request-id` are taken to be Foundry's because:

- Microsoft documents `apim-request-id` on Foundry's own
  [chat completions replies](https://learn.microsoft.com/en-us/azure/foundry/openai/latest), as
  "A request ID used for troubleshooting purposes".
- The replies the gateway made itself, for paths it did not know, had neither header.
- `x-ms-client-request-id` came and went with the Foundry route while the gateway stayed the same. It was on
  account chat, embeddings and Responses, and on a project's chat. It was not on a project's
  Responses, on reading a stored response, or on Content Safety, Language or an unknown path.
- The policy saved with the recordings sets neither. Policies it may have inherited were not saved.

`apim-request-id` was on every recorded reply. `x-ms-client-request-id` was on model routes once
the caller's credential was read: a token with no role got it, and a missing key did not. `/models`
embeddings had it only on the 404 for an unknown model. No reply was recorded directly, without the gateway,
so this is inference and not proof.

### Which reply has which

`x-request-id` and `x-ms-region` were on no reply the gateway made itself either. How far a request got
decided what its reply carried, and does here:

| Reply | `x-ms-region` | `x-request-id` | `x-ratelimit-*` |
| --- | --- | --- | --- |
| 401, or a path, method or version the account does not serve | No | No | No |
| Unknown path on a project | Yes | No | No |
| No such deployment, on the account | Yes | No | No |
| No `model`, a body that is not JSON, or a model that does not do what was asked, on the account | Yes | No | No |
| A project's own check of a value's type (`invalid_payload`) | Yes | No | No |
| Blocked prompt on chat | Yes | No | No |
| Content Safety and Language | Yes | No | No |
| 429 on embeddings | Yes | No | Token limit and reset only |
| An unknown field or a `temperature` out of range, on a model that is not Azure OpenAI's | Yes | No | Yes |
| A 422 on `/models` chat | Yes | Yes | Yes |
| Other 400s and 404s, and reading a stored response | Yes | Yes | No |
| Blocked prompt on Responses, a chat budget too small to answer in | Yes | Yes | Yes |
| An empty embeddings list, or an empty string in one | Yes | Yes | Tokens only |
| Model answers, and other 429s | Yes | Yes | Yes |

An injected fault has the first two, as other refusals do. No live 5xx was recorded.

## Before you ship

Re-test against a real resource:

1. Your model's parameter rules (`temperature`, `max_tokens`, effort, tools) on the model you deploy.
2. Every prompt that a content filter or Prompt Shields should block, and every one it should let through.
3. Token usage, cost and quota, including what a 429 does at your real limit.
4. Strict schemas and tool calls with your own schema, for the model you deploy.
5. Managed identity, role assignments and the exact `api-version` you will call.
6. Embedding dimensions, similarity thresholds and any semantic cache tuning.
7. Stored response retention, conversations and anything that uses agents or hosted tools.
8. The model name your code reads from a reply, and `system_fingerprint`.
