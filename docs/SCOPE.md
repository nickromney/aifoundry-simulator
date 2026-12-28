# Scope

The simulator is a local, Docker-first stand-in for the Microsoft Foundry
(formerly Azure AI Foundry) resource surface. It exists to exercise client code, gateway policies, and
operational behaviour — not to reproduce model quality or moderation
quality. Scope decisions and rationale: [ADR 0001](adr/0001-simulate-the-services-apim-defers-to.md).

Labels follow the sibling APIM simulator's discipline, enforced by
[contracts/contract_matrix.yml](../contracts/contract_matrix.yml) and
`tests/test_contract_matrix.py`:

- **supported** — the wire contract mirrors the documented Azure surface
- **adapted** — the wire contract mirrors Azure, but the content or verdict
  is deterministic simulation
- **deferred** — not implemented; listed so nobody discovers it the hard way

## Supported now

- Azure OpenAI deployment-scoped routes with `api-version` enforcement:
  `POST /openai/deployments/{deployment}/chat/completions`,
  `POST /openai/deployments/{deployment}/embeddings`
- Foundry v1 routes (model routed by body): `POST /openai/v1/chat/completions`,
  `/openai/v1/embeddings`, `/openai/v1/responses`, `GET /openai/v1/models`,
  Responses retrieval, input-item listing, cancellation, and deletion, and,
  under a project only, `/openai/v1/conversations`
- Azure AI Model Inference routes: `POST /models/chat/completions`,
  `/models/embeddings` with `2024-05-01-preview` or no version, as live, and
  an `extra-parameters` request header that changes nothing, as live. Azure treats this
  surface as legacy: the `azure-ai-inference` SDK is retired and its
  [migration guide](https://learn.microsoft.com/en-us/azure/foundry/how-to/model-inference-to-openai-migration)
  sends callers to `/openai/v1`. The REST routes are kept here for gateways
  and clients that still call them
- Auth via `api-key` header or `Authorization: Bearer`, Azure-shaped 401/404
  error envelopes, `DeploymentNotFound` (in the live
  v1 body, for an unknown deployment or `model`), `model_not_found` (`/openai/v1/models/{id}`),
  and 404 `Resource not found` for an unknown path, a wrong method, or an
  `api-version` that is not served: absent (except on `/models`), older than the
  first one, or dated in the future
- Content Safety service surface (2024-09-01 shapes): `text:analyze`,
  `text:shieldPrompt`, text blocklist CRUD and matching; keys in
  `Ocp-Apim-Subscription-Key` or `api-key`; documented blocklist limits
  (100 items per request, 64-character name, 128-character item text,
  1,024-character description, 64-character item id) on the data plane,
  with the violation error code adapted rather than Azure-verified
- Azure AI Language PII entity recognition: `POST /language/:analyze-text`
  (`2026-05-01`, `2025-11-15-preview`, `2025-11-01`, `2023-04-01`,
  `2022-05-01`) with `piiCategories`,
  `characterMask`/`entityMask`/`noMask` redaction policies, the 5-document
  and 5,120-character limits, and `Ocp-Apim-Subscription-Key` auth (see
  [PII.md](PII.md))
- Integrated RAI content filtering per deployment: prompt-side 400
  `content_filter` with `ResponsibleAIPolicyViolation` innererror,
  success-path `prompt_filter_results`/`content_filter_results`
  annotations (including `jailbreak` and an always-clear `indirect_attack`),
  output-side filtering with `finish_reason: "content_filter"`. The
  `innererror` follows the dated `2024-10-21` reference. Azure's v1 reference
  no longer documents it, but a live v1 chat jailbreak block sent it on 11 December
  2026. A block for a harm category was not recorded
- The Responses form of the same filtering: a blocked prompt is a 400
  whose error carries the verdict in `content_filters`, or, when streaming, a 200
  that streams a refusal and ends `incomplete`. A served response carries Azure's
  `content_filters` array (`source_type`, `blocked`,
  `content_filter_results`) for the prompt and the completion. The
  `content_filter_offsets` and `task_adherence` fields in Azure's schema are
  not emitted
- Semantic cache in front of chat deployments: cosine-distance lookup with
  `score_threshold` (distance; lower is stricter), TTL, per-deployment
  partitions, oldest-first eviction, hit/miss headers, SSE replay of cached
  hits, management stats/events/flush
- SSE streaming for chat completions, including `stream_options.include_usage`
- Text-only Responses streaming with the documented response event family;
  synchronous Responses are retained in an in-memory resource store when
  `store` is true
- Strict request validation for the locally implemented text model features:
  deployment names are the inference response `model`, unsupported parameters
  have explicit errors, and configured/runtime blocklist regexes are compiled
  before use
- Config-driven everything via one JSON file; management surface under
  `/foundry/management/*`; `foundrysim` CLI as a thin HTTP client
- Runtime-writable deployments, content filters, blocklists and blocklist
  items: one management URL each with PUT, GET and DELETE, request bodies in
  the config file's shape, and writes validated with the startup reference
  rules ([ADR 0002](adr/0002-runtime-writable-management-resources.md)).
  The config file sets the starting state; writes are process-local and lost
  on restart
- The official `openai` Python client, unmodified, as a tested caller:
  `AzureOpenAI` on the deployment-scoped routes and `OpenAI` on
  `/openai/v1` (chat, streaming, embeddings, Responses and its lifecycle,
  model listing), its error classes for the simulator's 400/401/404/429, and
  its retry loop against injected faults (`tests/test_openai_sdk.py`). Other
  SDKs (`azure-ai-inference`, `azure-ai-projects`, Semantic Kernel,
  LangChain) are not tested
- Per-deployment rate limits (`tokens_per_minute`, `requests_per_minute`,
  `request_window_seconds`): `x-ratelimit-*` headers (limit, remaining, reset
  and renewal period) on every answer, on the few 400s recorded with them, and 429 with `Retry-After` once a
  deployment's token window or request limit is spent. A deployment with no
  limit sends none; the example config limits `gpt-demo` and
  `text-embedding-demo`. The status, headers and `Retry-After` are
  the contract; admission is adapted (tokens are charged on arrival for an
  estimate of the prompt, as live charged them, over a fixed window; requests
  are given back one at a time, as live gave them back)
  ([RATE-LIMITS.md](RATE-LIMITS.md), [ADR 0004](adr/0004-deployment-rate-limits.md))
- `apim-request-id`, a new id, on every data-plane reply, and
  `x-ms-client-request-id` on the model routes that sent it live
  ([FIDELITY.md](FIDELITY.md#whose-headers-they-are)). The names and routes are
  the recorded ones; returning a caller's own id is adapted
- `x-ms-region` (always `local-simulator`) and `x-request-id` on the replies
  that had them live, refusals included
  ([FIDELITY.md](FIDELITY.md#which-reply-has-which))
- Operator fault rules on the inference routes (`/foundry/management/faults`):
  injected 429 with `Retry-After`, 500, 503 and added latency, selected by
  deployment, probability and a hit budget, reproducible from a seed. The
  status codes and `Retry-After` are the contract; the error bodies are
  adapted ([FAULTS-AND-RESET.md](FAULTS-AND-RESET.md))
- `POST /foundry/management/reset`: re-read the config file and drop every
  runtime write, cache entry, counter, stored Response and fault rule
  ([FAULTS-AND-RESET.md](FAULTS-AND-RESET.md))
- A project may declare zero, one or several of each resource, and the config
  file and the management API agree on what is valid:
  - `deployments` may be empty or absent (the API can delete down to zero).
    With none, `/foundry/health`, `/foundry/startup`, the root hint and the
    management status and lists still answer; `/openai/v1/models` is an empty
    list; chat and embeddings on any deployment name return 404
    `DeploymentNotFound`, and a `model`-less or unknown-`model` body returns a
    4xx; Content Safety and Language still answer 200
  - The built-in `default` content filter is injected at load, and a
    deployment that omits `content_filter` uses it. `DELETE
    content-filters/default` returns 409 (PUT replaces its settings)
  - A set `semantic_cache.embeddings_deployment` must name an existing
    embeddings deployment whether or not the cache is enabled, at the root and
    per deployment, at load and on every write. A root default that names one
    needs it to exist, so a config with no deployments cannot also name a root
    embeddings deployment, and the deployment a root default names cannot be
    deleted at runtime. Delete conflicts name the users: `... is used by
    deployment(s) [...]`
  - `auth.entra.role_assignments` accept only the roles the simulator
    recognises (Cognitive Services OpenAI User, Cognitive Services OpenAI
    Contributor, Cognitive Services User, Azure AI User and its 2026 name
    Foundry User); an unknown role
    fails the load and the message lists the known ones
- Names that arrive inside a request are checked when the request is served,
  not when config or management resources are written: `blocklistNames` in a
  `text:analyze` body (404 `ResourceNotFound` for an unknown list), the deployment name
  in an `/openai/deployments/{name}/...` path (404 `DeploymentNotFound`, 400
  for a deployment of the wrong kind), `model` in `/openai/v1` bodies (404
  `DeploymentNotFound`, as live), and `model` in `/models` bodies (404
  `model_not_found`, 400 for the wrong kind). A
  deployment deleted at runtime therefore stops serving at once, with no
  other resource noticing
- A Terraform/OpenTofu provider over those resources, built from this
  checkout ([terraform-provider-foundrysim](../terraform-provider-foundrysim/README.md))
- `GET /openapi.json`: the simulator's own generated route list, served
  without authentication. It has no Azure counterpart and is not Azure's
  published specification: it lists every route with its path parameters,
  but not request or response bodies, which the handlers validate
  themselves. The interactive `/docs` and `/redoc` pages are turned off

- `GET` and `DELETE /foundry/management/requests`: a log of the newest 1,000
  inference requests, each with its deployment, operation, status, outcome
  (`ok`, `content_filter`, `rate_limited`, `fault`, `error`), reported tokens,
  time taken and semantic-cache status, plus per-deployment totals. Prompts
  and answers are never recorded. A request that stops before a deployment
  is resolved (no key, unknown deployment) is not logged. Content Safety and
  Language calls are not logged. In memory only; `reset` starts a new log
- `GET /foundry/console/`: an operator console served by the simulator
  itself as four static files, laid out like the Foundry portal (Home,
  Build, Manage) with a separate group for simulator-only controls. It
  reads and writes through the management API and asks for the admin key in
  the page; it is not a copy of the Foundry portal and has no agents,
  evaluations, fine-tuning or model catalogue
  ([docs/CONSOLE.md](CONSOLE.md))

`foundrysim inspect` composes existing read-only endpoints into a versioned JSON
evidence envelope; partial failures produce exit 1. It is a non-atomic client
observation, with no new HTTP surface or hosted-agent capability.

## Adapted (deterministic simulation, real wire shapes)

- Function calling on chat completions and Responses. No model decides to
  call a tool: one is called when `tool_choice` names a function or is
  `required`, or when the last user message carries
  `[simulate:tool_call=<name>]` or `[simulate:tool_call=<name>:{json}]` for a
  declared tool. Arguments are the trigger's JSON, else the smallest value
  that fits the function's `parameters` schema. A tool result sent back is
  echoed in the next answer. A request that declares tools is never served
  from the semantic cache. Hosted tool types are refused
- Structured output (`response_format` on chat, `text.format` on Responses):
  `json_object` returns a fixed JSON object that echoes the prompt, and
  `json_schema` returns the smallest value that fits the schema (required
  properties, first `enum` value, `minimum` for numbers, the first `anyOf`
  branch), with properties in schema order. Malformed nested schemas are a
  400 in every mode, and `strict: true` enforces the strict subset a live
  deployment held to; strict chat formats bypass the semantic cache. A token
  limit cuts it mid-JSON
- Responses state: `previous_response_id` continues from a stored response,
  and, through a project only, `/openai/v1/conversations` (create, read, update, delete, and item
  list, add, read, delete) holds items that a request with `conversation`
  reads and appends to. The earlier turns are in the prompt, so `input_tokens`
  grows, but the echo still answers only the last message. An item sent with
  an ID the conversation already holds is stored under a new one, so `after`
  and a delete each name one item (not checked against live). In memory only
- Reasoning effort (`reasoning.effort` on Responses, `reasoning_effort` on
  chat). No model thinks: each effort spends a fixed number of reasoning
  tokens before the answer, counted in usage and towards the output limit, and
  a limit that reasoning uses up leaves no answer. Any deployment accepts it.
  A deployment whose `model` is listed in `app/model_rules.py`
  (`gpt-6.1-terra`) also refuses what that model refused live (`temperature`
  and `top_p` while it reasons, `max_tokens`, effort `minimal`, and function tools with an effort on chat)
  and has its default effort, spent when the last user message asks a
  question and no tool is called. No other deployment reasons unless asked
  ([MODEL-SERVING.md](MODEL-SERVING.md#reasoning))
- A reasoning item sent back to Responses is taken when the simulator made it,
  stored or not, or when it carries `encrypted_content`, which is not read. Any
  other is a 400, worded as live refused an id it never made
- The Responses fields `user`, `safety_identifier`, `prompt_cache_key`,
  `truncation` and the `include` values for hosted tools and images are checked,
  reported back where a reply has the field, and change nothing. The fields and
  values still refused are listed in
  [MODEL-SERVING.md](MODEL-SERVING.md#smaller-v1-inputs)
- `service_tier` (`auto`, `default`, `flex`, `priority`) is checked and
  reported back, with `auto` reported as `default`. Nothing is faster or slower
- `x-ms-served-model` on a 200 when the deployment's model version is known,
  and the defaults the account endpoint's Responses reply reports for fields
  the request left out ([MODEL-SERVING.md](MODEL-SERVING.md#smaller-v1-inputs))
- `model: "auto"` (Azure's model router) on the v1 chat and Responses routes
  is answered by the first chat deployment, whose name is the response's
  `model`, unless a deployment is itself named `auto`
- The Foundry project endpoint, `/api/projects/{project}/openai/v1/...`,
  serves the same v1 API, without embeddings. Projects are not modelled: every project name
  reaches the one resource
- `text:detectProtectedMaterial` answers `detected: true` only for text that
  carries `[simulate:protected-material]`; there is no corpus of protected text
- PII `syntheticReplacement` swaps each entity for a stand-in of its own kind
  from a small fixed set of reserved values, chosen by the entity's text, so
  the same value is always replaced the same way. Azure picks at random
- Deployment `sku`, `model_version` and `version_upgrade_option`: Azure's
  deployment type and version policy, validated, stored and reported by the
  management API and the Terraform provider. `sku` and `version_upgrade_option`
  change nothing a caller sees. `model_version` sets `x-ms-served-model` on a
  200, and the underlying `model` selects the model's rules

- Completions echo the prompt deterministically; `usage` numbers are
  estimated at about 4 characters per token (`app/engine.py:estimate_tokens`) (good for exercising token policies,
  wrong for billing)
- Embeddings are feature-hash vectors — similarity is lexical, not semantic
  (see [SEMANTIC-CACHE.md](SEMANTIC-CACHE.md))
- Model output is deterministic and text-only; accepted sampling and penalty
  fields are validated for wire compatibility but do not turn the simulator
  into a quality or randomness benchmark
- Content safety verdicts come from simulation triggers, configurable
  lexicons, and jailbreak pattern heuristics (see
  [CONTENT-SAFETY.md](CONTENT-SAFETY.md)); severity quality is not simulated.
  `[simulate:output-<category>=n]` is honoured only by the integrated output
  filter; the simulated model rewrites it to the prompt-side form in the
  completion it echoes, so a clean prompt yields a completion any analyzer
  scores as harmful. `output-jailbreak` is ignored
- PII entities come from regex detectors (Email, PhoneNumber, Luhn-checked
  CreditCardNumber, USSocialSecurityNumber, UKNationalInsuranceNumber,
  IPv4 IPAddress) and `[simulate:pii=Person:<name>]` triggers; offsets in
  Azure's default text elements leave out two joining rules (see [PII.md](PII.md))
- `EightSeverityLevels` output returns the same 0–7 value the trigger or
  lexicon produced; lexicon bands only emit 2/4/6
- Gateway pairing (`PAIRING-APIM-FRAGMENTS`): `tests/test_gateway_pairing_contract.py`
  pins the service-side values the sibling's `core-pii` and `core-content-safety`
  fragment smoke depends on (deployment `gpt-nofilter`, demo key, echo text,
  `system_fingerprint`, Violence 4/6 for the directives, Prompt Shields,
  asterisk redaction) and, for its unmerged semantic cache and
  `core-pii-response` checks, the deterministic `text-embedding-demo`
  embeddings, no service-side cache on `gpt-nofilter`, a new completion id per
  model call and an email address echoed in the completion. It does not run the gateway; the fragments and their
  smoke are owned by the sibling
  (https://github.com/nickromney/apim-simulator/tree/main/examples/policy-fragments)

## Deferred

- Image, multimodal, and audio surfaces (`image:analyze`, vision inputs)
- Groundedness detection and custom categories (Azure retires both on
  30 April 2027), protected material for code
- Other Language `analyze-text` kinds, async `analyze-text/jobs`,
  conversation and document PII
- Hosted tools (file search, code interpreter, web search, computer use, MCP),
  multimodal Responses input, background jobs, compaction, reasoning
  summaries and encrypted reasoning content
- The Foundry Agent Service: agents, `agent_reference`, hosted agents,
  workflows and memory stores. The project endpoint serves only the v1 API
- Files, batches, vector stores, evals, fine-tuning, realtime, and the
  Anthropic Messages endpoint
- Embeddings formats beyond `float` and `base64`, token-array input, and
  model-specific embedding task modes
- Durable Responses state and cross-instance response sharing (a stored
  response's input items page in memory: default 20, `limit` 0–100, `order`
  and `after`)
- Semantic caching for the Responses/embeddings surfaces (chat completions
  only, matching the APIM policy's target)
- External cache/vector stores (Redis/RediSearch) and cross-instance state —
  everything is in-memory and resets on restart
- Entra ID token *issuance*: no IMDS or Entra token endpoint. Token
  validation and role checks are opt-in via `auth.entra` (issuer + JWKS,
  flat role map, no RBAC scope inheritance)
- Persisting runtime management writes, or writing them back to the config
  file; changing resource-level settings (`name`, `auth`, root
  `semantic_cache`, `content_safety`) without a restart
- The `azapi`/`azurerm` providers deploying to the simulator unchanged (an
  ARM facade); the sibling's analysis applies here too
- Gateway concerns (per-subscription or per-key token limits, quotas,
  products, subscriptions) — that is the sibling APIM simulator's job;
  compose the two instead
  (see [examples/apim-integration](../examples/apim-integration/README.md)).
  A deployment's own TPM/RPM is supported, above
- Provisioned-throughput (PTU) behaviour and quota shared between deployments
- Model quality of any kind, including tokenizer-accurate counting

## Out of scope permanently

- Production use of any kind: no TLS, demo keys in the repo, in-memory state
- Real moderation quality — a lexicon is not a classifier, and the docs
  repeat this wherever a verdict appears
