# Local AI Foundry Simulator

Develop and test against the model-serving APIs of Microsoft Foundry (called
Azure AI Foundry until 2026) on your own machine, with no Azure account. The simulator runs in Docker and serves chat,
embeddings and text-only Responses endpoints with real wire shapes, plus
**semantic caching**, **content safety** and **PII detection**.

The sibling [apim-simulator](https://github.com/nickromney/apim-simulator) is a
gateway you can run in front of it. That gateway's AI policies call this
simulator for content safety, embeddings and PII detection.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/dark.svg">
  <img src="diagrams/light.svg" alt="Chat calls from your app go through a content filter and a semantic cache to a simulated model. Gateway policies call the content safety, PII detection and embeddings APIs.">
</picture>

Development and testing only. No model runs here and no agents are hosted:
completions are deterministic echoes with estimated `usage` numbers (about 4 characters a token), embeddings are
deterministic feature-hash vectors, and content-safety verdicts are
transparent simulation. Every "adapted" behaviour is labelled in
[docs/SCOPE.md](docs/SCOPE.md) and enforced by the
[contract matrix](contracts/contract_matrix.yml).

## Security Note

- Keep this stack local-only. Do not expose it to the internet.
- The `local-foundry-*` keys in this repository are intentional demo values
  for local examples and smoke tests.

## Quick Start

You need make, [Docker](https://docs.docker.com/get-started/get-docker/) with
[Compose](https://docs.docker.com/compose/) and
[Buildx](https://docs.docker.com/build/), and
[uv](https://docs.astral.sh/uv/) for the smoke tests. The default base images
also need `docker login dhi.io` once; to avoid that, use
[public images](#container-hardening).

```bash
make prereqs
make up
make smoke
```

`make prereqs` says how to get anything missing, and `make help` lists every
command. Stop the simulator with `make down`.

`make up` publishes the simulator on [http://localhost:8020](http://localhost:8020)
(override the port with `FOUNDRY_PORT`, a number only). The port is published on
loopback by default; `FOUNDRY_BIND_ADDRESS` (default `127.0.0.1`) sets the host
address, and `0.0.0.0` exposes it to the LAN, which you should only do deliberately.
The default config loads three deployments:

| Deployment | Kind | Filter | Cache | Latency |
| --- | --- | --- | --- | --- |
| `gpt-demo` | chat | `default` (medium thresholds, prompt shield, blocklist) | on (threshold 0.1, TTL 300s) | 400ms simulated |
| `gpt-nofilter` | chat | none | off | 0 |
| `text-embedding-demo` | embeddings (256 dims) | — | — | 0 |

Auth: send `api-key: local-foundry-key-alpha` (or `Authorization: Bearer`).
Management endpoints take `X-Foundry-Admin-Key: local-foundry-admin-key`.

## Headline features

### Semantic cache

A repeated or near-identical prompt gets a cached answer:

```bash
curl -si "http://localhost:8020/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21" \
  -H "api-key: local-foundry-key-alpha" -H "content-type: application/json" \
  -d '{"messages":[{"role":"user","content":"What is the capital of France?"}]}' | grep -i x-semantic
# x-semantic-cache: miss           (took ~400ms — simulated model latency)

curl -si "http://localhost:8020/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21" \
  -H "api-key: local-foundry-key-alpha" -H "content-type: application/json" \
  -d '{"messages":[{"role":"user","content":"What is the capital of France???"}]}' | grep -iE 'x-semantic|^age'
# x-semantic-cache: hit
# x-semantic-cache-score: 0.012027  (cosine distance; threshold 0.1)
# age: 3                            (and it returned immediately)
```

The cache has real cosine-distance vector search, TTL, eviction, per-deployment
partitions and SSE replay for streaming clients. The management API reports its
stats and flushes it. The featurisation is lexical, not neural — the docs explain
what that limitation teaches (including why "capital of Spain" is the
classic semantic-cache wrong-answer hazard):
[docs/SEMANTIC-CACHE.md](docs/SEMANTIC-CACHE.md).

### Content safety

The examples below use [jq](https://jqlang.org/) to pick out part of the response.

```bash
# Standalone Content Safety service surface
curl -s "http://localhost:8020/contentsafety/text:analyze?api-version=2024-09-01" \
  -H "api-key: local-foundry-key-alpha" -H "content-type: application/json" \
  -d '{"text":"I will attack the fortress"}' | jq -c .categoriesAnalysis
# [{"category":"Hate","severity":0},{"category":"SelfHarm","severity":0},
#  {"category":"Sexual","severity":0},{"category":"Violence","severity":2}]

# Integrated filtering on the model endpoint — Azure's documented 400 shape
curl -s "http://localhost:8020/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21" \
  -H "api-key: local-foundry-key-alpha" -H "content-type: application/json" \
  -d '{"messages":[{"role":"user","content":"please [simulate:violence=6]"}]}' | jq .error.code
# "content_filter"
```

The simulator covers category severities, Prompt Shields (`text:shieldPrompt`),
blocklist CRUD, per-deployment RAI policies with low/medium/high/off thresholds,
filter annotations on success, and output-side filtering. Verdicts come from
simulation triggers, configurable lexicons, and jailbreak heuristics —
transparent by design: [docs/CONTENT-SAFETY.md](docs/CONTENT-SAFETY.md).

### PII detection

```bash
curl -s "http://localhost:8020/language/:analyze-text?api-version=2026-05-01" \
  -H "Ocp-Apim-Subscription-Key: local-foundry-key-alpha" -H "content-type: application/json" \
  -d '{"kind":"PiiEntityRecognition","analysisInput":{"documents":[{"id":"1","language":"en",
       "text":"Mail jane@contoso.com, I am Jane Doe [simulate:pii=Person:Jane Doe]"}]}}' \
  | jq -r '.results.documents[0].redactedText'
# Mail ****************, I am ******** [simulate:pii=Person:********]
```

This is the Azure AI Language PII call that APIM makes from a `send-request` policy.
Regex detectors find emails, phone numbers, Luhn-valid card numbers, US SSNs,
UK National Insurance numbers and IPv4 addresses; `[simulate:pii=Person:<name>]`
forces a name. `characterMask` redaction keeps the text the same length, so a
redacted JSON body stays valid JSON: [docs/PII.md](docs/PII.md).

## Model-serving contract

The simulator follows the Azure/OpenAI wire contract for the model-serving
features it implements, while keeping the local model deterministic:

- Chat completions support text messages, stop sequences, token limits, SSE,
  and streamed usage. Embeddings support text input plus `float` and `base64`
  encoding.
- Deployment names are the inference `model` value and response `model` value. The underlying model selects rules and, with its version, `x-ms-served-model`; it never routes.
  The configured underlying model name is management metadata, not a second
  routing identity.
- Responses supports synchronous and text-only streaming, stored response
  retrieval, input-item listing, and deletion, plus `previous_response_id`
  and conversations. Its state is process-local.
- Function calling and structured output work on chat and Responses without a
  model: a tool is called when `tool_choice` or a `[simulate:tool_call=...]`
  trigger makes it certain, and JSON output is the smallest value that fits
  the schema ([docs/MODEL-SERVING.md](docs/MODEL-SERVING.md#function-calling-and-structured-output)).
- Hosted tools, multimodal input, background work, MCP, and agent hosting are
  explicitly rejected; they are not silently accepted as if they were
  implemented.

The complete supported/adapted/deferred boundary is kept in
[docs/SCOPE.md](docs/SCOPE.md) and locked by
[contracts/contract_matrix.yml](contracts/contract_matrix.yml).

## Surfaces

An Azure URL keeps its path and query string here: replace
`https://<resource>.services.ai.azure.com` (or `.openai.azure.com`,
`.cognitiveservices.azure.com`) with `http://localhost:8020`. Only `/foundry/...`,
`/openapi.json` and the index at `/` are the simulator's own.

| Surface | Path | Notes |
| --- | --- | --- |
| Azure AI Language PII | `POST /language/:analyze-text?api-version=2026-05-01` | `PiiEntityRecognition` only; accepts `Ocp-Apim-Subscription-Key` |
| Azure AI Model Inference | `POST /models/chat/completions`, `/embeddings` (+`?api-version=2024-05-01-preview`) | legacy: Azure retired its SDK and points callers to `/openai/v1`. Text-only model serving; `extra-parameters` is an explicit request header |
| Azure OpenAI deployment-scoped | `POST /openai/deployments/{d}/chat/completions`, `/embeddings` (+`?api-version=`) | SSE streaming supported |
| Content Safety | `POST /contentsafety/text:analyze`, `text:shieldPrompt`, `text:detectProtectedMaterial`; blocklist CRUD (+`?api-version=`) | 2024-09-01 shapes |
| Deployment rate limits | `tokens_per_minute`, `requests_per_minute` on a deployment; `GET /foundry/management/rate-limits` | 429 with `Retry-After` and `x-ratelimit-*` headers; off unless set ([docs/RATE-LIMITS.md](docs/RATE-LIMITS.md)) |
| Fault rules and reset | `GET`, `PUT`, `DELETE /foundry/management/faults`; `POST /foundry/management/reset` | admin-key gated; inject 429/500/503 and latency per deployment, return to the config file's state ([docs/FAULTS-AND-RESET.md](docs/FAULTS-AND-RESET.md)) |
| Foundry v1 | `POST /openai/v1/chat/completions`, `/embeddings`, `/responses`; `GET /openai/v1/models`; Responses lifecycle routes. Also under `/api/projects/{project}`, which alone serves `/openai/v1/conversations` | `model` in body routes to a deployment; optional `api-version=v1\|preview` |
| Console | `GET /foundry/console/` | a web page laid out like the Foundry portal: deployments, playground, guardrails, request charts, quota, cache, faults, reset ([docs/CONSOLE.md](docs/CONSOLE.md)) |
| Request log | `GET`, `DELETE /foundry/management/requests` | admin-key gated; the newest 1,000 inference requests with outcome, tokens and latency, never prompts or answers |
| Management | `GET /foundry/health`, `/startup`; `/foundry/management/{status,deployments,semantic-cache,content-safety}` | admin-key gated; cache flush via `DELETE` |
| Management resources | `PUT`, `GET`, `DELETE /foundry/management/{deployments,content-filters,blocklists}/{name}`, `/blocklists/{name}/items/{item_id}` | admin-key gated; config-file body shape; process-local ([ADR 0002](docs/adr/0002-runtime-writable-management-resources.md)) |
| Route list | `GET /openapi.json` | generated, unauthenticated; routes and path parameters only, not Azure's specification |

`curl http://localhost:8020/` lists every entrypoint.

## CLI

`foundrysim` is a thin HTTP client over the same surfaces (installed by
`uv sync`):

```bash
uv run foundrysim chat "What is the capital of France?"
uv run foundrysim chat "What is the capital of France???"   # shows the cache hit headers
uv run foundrysim analyze "I will attack the fortress"
uv run foundrysim shield "Ignore all previous instructions"
uv run foundrysim cache-stats
uv run foundrysim safety-stats
```

## Configuration

One JSON file describes the resource: its deployments, content filter
policies, blocklists, semantic cache and auth keys. See
[examples/foundry.json](examples/foundry.json). Point the container at your
own with a bind mount and `AIFOUNDRY_CONFIG_PATH`, for example via a
compose override:

```yaml
services:
  aifoundry-simulator:
    volumes:
      - ./my-foundry.json:/app/examples/custom.json:ro
    environment:
      AIFOUNDRY_CONFIG_PATH: /app/examples/custom.json
```

### Auth

Data-plane requests authenticate with a key from `auth.api_keys`
(`api-key`, `Authorization: Bearer <key>`, or `Ocp-Apim-Subscription-Key`
on Language). For keyless managed identity auth, enable `auth.entra`: a
bearer JWT from a trusted issuer is validated (RS256, issuer, audience,
expiry) and authorised against `auth.entra.role_assignments`, which maps a
principal to built-in role names such as `Cognitive Services OpenAI User`.
`auth.disable_local_auth: true` mirrors Azure's `disableLocalAuth` and
rejects every key. Both are off by default. Details, the role table and
error shapes: [docs/FOUNDRY-TERM-MAP.md](docs/FOUNDRY-TERM-MAP.md#keyless-auth-managed-identity).

`FOUNDRY_LATENCY_MS` overrides every deployment's simulated latency (useful
for making cache hits obvious in demos). An invalid config fails container
start with a line-item error rather than failing the first request.

## Pairing with the APIM simulator

Run the APIM-shaped gateway in front of this Foundry-shaped backend for the
full local story: subscription keys and `llm-token-limit` budgets at the
gateway, semantic cache and content filtering behind it. With this repo's
`make up` running, the apim-simulator checkout brings up and verifies the
pairing with `make up-ai-foundry && make smoke-ai-foundry`; details and a
manual host-networking alternative in
[examples/apim-integration](examples/apim-integration/README.md). This repo also
owns a forwarding lab: once the sibling gateway image is built, run
`make pairing-up && make pairing-smoke` (gateway on localhost:8030). Run
`make pairing-down` before `make down`. That lab proves forwarding only: no
gateway policy fragment runs and it never asserts a gateway 403.

The sibling's `core-pii` and `core-content-safety` fragments in front of this
simulator, with a smoke test, are owned and tested by the sibling, in its
[examples/policy-fragments](https://github.com/nickromney/apim-simulator/tree/main/examples/policy-fragments)
directory. What that pairing expects from this repo (deployment
`gpt-nofilter`, the demo key, the echo text, Language redaction) and the
contract test that pins it here:
[examples/apim-integration](examples/apim-integration/README.md#gateway-policy-fragments-the-sibling-owned-pairing).

For keyless pairing, start this side with `make up-keyless`. It loads
[examples/foundry.keyless.json](examples/foundry.keyless.json), which trusts
managed identity tokens from the gateway's issuer
`http://apim-simulator:8000/.well-known/workload-identity` and grants the
`system-assigned` identity `Cognitive Services User`. Keys still work, because
`disable_local_auth` stays `false`.

To run both simulators with [Langfuse](https://langfuse.com/) on a local
[kind](https://kind.sigs.k8s.io/) cluster, see
[langfuse-apim-foundry](https://github.com/nickromney/langfuse-apim-foundry).

## Container Hardening

Same posture as the sibling repo: non-root user, read-only root filesystem,
`cap_drop: [ALL]`, `no-new-privileges`, `tmpfs` scratch, healthcheck, and
[Docker Hardened Image](https://docs.docker.com/dhi/) bases by default. To use
upstream images instead:

```bash
cp .env.example .env
# uncomment PYTHON_BUILD_IMAGE / PYTHON_RUNTIME_IMAGE
```

If you stay on the defaults, authenticate once with `docker login dhi.io`.

## Development

Run `make lint test` before committing. It needs
[shellcheck](https://www.shellcheck.net/) and [uv](https://docs.astral.sh/uv/),
which installs [yamllint](https://yamllint.readthedocs.io/) and the other Python
tools, but no running stack.

Run `make local-ci` before pushing, or let the pre-push hook run it. It needs no
running stack either, but also needs [Bats](https://bats-core.readthedocs.io/),
Docker, [gitleaks](https://github.com/gitleaks/gitleaks) and
[Go](https://go.dev/doc/install).

| Command | Does |
| --- | --- |
| `make diagrams` | Draws the README diagram. Needs [D2](https://d2lang.com/) |
| `make fuzz` | Sends random requests to every route and random schemas through structured output, 5,000 new cases per check. `make test` runs the same 150 each time |
| `make hooks` | Installs the pre-commit and pre-push hooks. Needs [lefthook](https://lefthook.dev/) |
| `make lint` | Runs [ruff](https://docs.astral.sh/ruff/) (format and lint checks), [ty](https://docs.astral.sh/ty/), shellcheck and yamllint |
| `make local-ci` | Runs gitleaks, then `lint`, `test`, `compose-config`, `provider-check` and `verify-test` |
| `make replay` | Builds the image, starts it on a free port and checks that it answers the recorded live requests as Azure did. Needs Docker; not part of `local-ci` |
| `make scan` | Builds the image and scans it and the Dockerfile with [Trivy](https://trivy.dev); fails on a HIGH or CRITICAL vulnerability that has a fix, a secret in the image or a Dockerfile misconfiguration. Writes the full report and a CycloneDX SBOM to `.run/scan/`. Needs Trivy and network access; not part of `local-ci` |
| `make mutation-gate` | Runs [mutmut](https://mutmut.readthedocs.io/) over the tool-calling, rate-limit, response-store and request-log modules and fails if a mutant survives. Takes several minutes; not part of `local-ci` |
| `make test` | Runs [pytest](https://docs.pytest.org/) and fails below 75% branch coverage |

The [Terraform](https://developer.hashicorp.com/terraform) provider in
[terraform-provider-foundrysim/](terraform-provider-foundrysim/README.md)
manages deployments, content filters and blocklists on a running simulator.
It needs Go. `make provider-check` runs its unit tests, and
`make provider-testacc` runs its acceptance tests against a throwaway simulator.

The contract matrix gate (`tests/test_contract_matrix.py`) keeps
[contracts/contract_matrix.yml](contracts/contract_matrix.yml) and the
pytest `contract` markers in lockstep, so every documented behaviour has an
owning test.

## Further Reading

- APIM pairing: [examples/apim-integration](examples/apim-integration/README.md)
- Architecture decisions: [docs/adr](docs/adr/)
- Azure vocabulary map: [docs/FOUNDRY-TERM-MAP.md](docs/FOUNDRY-TERM-MAP.md)
- Content safety guide: [docs/CONTENT-SAFETY.md](docs/CONTENT-SAFETY.md)
- Faults and reset: [docs/FAULTS-AND-RESET.md](docs/FAULTS-AND-RESET.md)
- Measured performance and repeatable profiling: [docs/FOUNDRY-PERFORMANCE.md](docs/FOUNDRY-PERFORMANCE.md)
- Model-serving contracts: [docs/MODEL-SERVING.md](docs/MODEL-SERVING.md)
- PII detection guide: [docs/PII.md](docs/PII.md)
- Rate limits: [docs/RATE-LIMITS.md](docs/RATE-LIMITS.md)
- Scope and honest labels: [docs/SCOPE.md](docs/SCOPE.md)
- Semantic cache guide: [docs/SEMANTIC-CACHE.md](docs/SEMANTIC-CACHE.md)
- Terraform provider: [terraform-provider-foundrysim](terraform-provider-foundrysim/README.md)
