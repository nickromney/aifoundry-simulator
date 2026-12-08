# Scope

The simulator is a local, Docker-first stand-in for the Azure AI Foundry
resource surface. It exists to exercise client code, gateway policies, and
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
  and Responses retrieval, input-item listing, cancellation, and deletion
- Azure AI Model Inference routes: `POST /models/chat/completions`,
  `/models/embeddings` with the documented `2025-04-01` version (the legacy
  `2024-05-01-preview` version is accepted too) and
  `extra-parameters` request-header handling (`error`/`drop`; unsupported
  pass-through is reported rather than silently ignored)
- Auth via `api-key` header or `Authorization: Bearer`, Azure-shaped 401/404
  error envelopes, `DeploymentNotFound`, `model_not_found`,
  `MissingApiVersionParameter`
- Content Safety service surface (2024-09-01 shapes): `text:analyze`,
  `text:shieldPrompt`, text blocklist CRUD and matching; keys in
  `Ocp-Apim-Subscription-Key` or `api-key`; documented blocklist limits
  (100 items per request, 64-character name, 128-character item text,
  1,024-character description, 64-character item id) on the data plane,
  with the violation error code adapted rather than Azure-verified
- Azure AI Language PII entity recognition: `POST /language/:analyze-text`
  (`2026-05-01`, `2025-11-15-preview`) with `piiCategories`,
  `characterMask`/`entityMask`/`noMask` redaction policies, the 5-document
  and 5,120-character limits, and `Ocp-Apim-Subscription-Key` auth (see
  [PII.md](PII.md))
- Integrated RAI content filtering per deployment: prompt-side 400
  `content_filter` with `ResponsibleAIPolicyViolation` innererror,
  success-path `prompt_filter_results`/`content_filter_results`
  annotations, output-side filtering with `finish_reason: "content_filter"`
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
- Per-deployment rate limits (`tokens_per_minute`, `requests_per_minute`):
  429 with `Retry-After` and `x-ratelimit-*` headers once a deployment's
  60-second window is spent. The status, headers and `Retry-After` are the
  contract; admission is adapted (tokens are charged from reported usage
  after the answer, one fixed window)
  ([RATE-LIMITS.md](RATE-LIMITS.md), [ADR 0004](adr/0004-deployment-rate-limits.md))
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
    Contributor, Cognitive Services User, Azure AI User); an unknown role
    fails the load and the message lists the known ones
- Names that arrive inside a request are checked when the request is served,
  not when config or management resources are written: `blocklistNames` in a
  `text:analyze` body (404 `NotFound` for an unknown list), the deployment name
  in an `/openai/deployments/{name}/...` path (404 `DeploymentNotFound`, 400
  for a deployment of the wrong kind), and `model` in `/openai/v1` and
  `/models` bodies (404 `model_not_found`, 400 for the wrong kind). A
  deployment deleted at runtime therefore stops serving at once, with no
  other resource noticing
- A Terraform/OpenTofu provider over those resources, built from this
  checkout ([terraform-provider-foundrysim](../terraform-provider-foundrysim/README.md))
- `GET /openapi.json`: the simulator's own generated route list, served
  without authentication. It has no Azure counterpart and is not Azure's
  published specification: it lists every route with its path parameters,
  but not request or response bodies, which the handlers validate
  themselves. The interactive `/docs` and `/redoc` pages are turned off

`foundrysim inspect` composes existing read-only endpoints into a versioned JSON
evidence envelope; partial failures produce exit 1. It is a non-atomic client
observation, with no new HTTP surface or hosted-agent capability.

## Adapted (deterministic simulation, real wire shapes)

- Completions echo the prompt deterministically; `usage` numbers use a
  ~4-characters-per-token heuristic (good for exercising token policies,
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
  IPv4 IPAddress) and `[simulate:pii=Person:<name>]` triggers; offsets count
  code points rather than Azure's default text elements (see [PII.md](PII.md))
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
- Protected material detection, groundedness detection, custom categories
- Other Language `analyze-text` kinds, async `analyze-text/jobs`, PII
  `syntheticReplacement`, conversation and document PII
- Tool/function calling, multimodal Responses input, background jobs,
  conversations, MCP, and agent hosting
- Embeddings formats beyond `float` and `base64`, token-array input, and
  model-specific embedding task modes
- Durable Responses state, pagination beyond the in-memory input list, and
  cross-instance response sharing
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
