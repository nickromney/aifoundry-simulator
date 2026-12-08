# Local AI Foundry Simulator

Docker-first Azure AI Foundry lab for local model-serving work: chat,
embeddings, and text-only Responses endpoints with real wire shapes, **semantic caching**, and
**content safety** — the two capabilities the sibling
[apim-simulator](https://github.com/nickromney/apim-simulator) deliberately
defers because they belong to the service behind the gateway, not the
gateway. This repo is that service.

Development and testing only. No model runs here and no agents are hosted:
completions are deterministic echoes with real `usage` numbers, embeddings are
deterministic feature-hash vectors, and content-safety verdicts are
transparent simulation. Every "adapted" behaviour is labelled in
[docs/SCOPE.md](docs/SCOPE.md) and enforced by the
[contract matrix](contracts/contract_matrix.yml).

## Security Note

- Keep this stack local-only. Do not expose it to the internet.
- The `local-foundry-*` keys in this repository are intentional demo values
  for local examples and smoke tests.

## Quick Start

```bash
make prereqs
make up
make smoke
```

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

## The two headline features

### Semantic cache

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

Real cosine-distance vector search, TTL, eviction, per-deployment
partitions, SSE replay for streaming clients, stats and flush via the
management API. The featurisation is lexical, not neural — the docs explain
what that limitation teaches (including why "capital of Spain" is the
classic semantic-cache wrong-answer hazard):
[docs/SEMANTIC-CACHE.md](docs/SEMANTIC-CACHE.md).

### Content safety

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

Category severities, Prompt Shields (`text:shieldPrompt`), blocklist CRUD,
per-deployment RAI policies with low/medium/high/off thresholds, filter
annotations on success, output-side filtering. Verdicts come from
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

The Azure AI Language PII call APIM makes from a `send-request` policy.
Regex detectors find emails, phone numbers, Luhn-valid card numbers, US SSNs,
UK National Insurance numbers and IPv4 addresses; `[simulate:pii=Person:<name>]`
forces a name. `characterMask` redaction keeps the text the same length, so a
redacted JSON body stays valid JSON: [docs/PII.md](docs/PII.md).

## Model-serving contract

The simulator follows the Azure/OpenAI wire contract for the model-serving
features it implements, while keeping the local model deterministic:

- Deployment names are the inference `model` value and response `model` value.
  The configured underlying model name is management metadata, not a second
  routing identity.
- Chat completions support text messages, stop sequences, token limits, SSE,
  and streamed usage. Embeddings support text input plus `float` and `base64`
  encoding.
- Responses supports synchronous and text-only streaming, stored response
  retrieval, input-item listing, and deletion. Its state is process-local.
- Tools, function calling, multimodal input, background work, conversations,
  MCP, and agent hosting are explicitly rejected; they are not silently
  accepted as if they were implemented.

The complete supported/adapted/deferred boundary is kept in
[docs/SCOPE.md](docs/SCOPE.md) and locked by
[contracts/contract_matrix.yml](contracts/contract_matrix.yml).

## Surfaces

| Surface | Path | Notes |
| --- | --- | --- |
| Azure OpenAI deployment-scoped | `POST /openai/deployments/{d}/chat/completions`, `/embeddings` (+`?api-version=`) | SSE streaming supported |
| Foundry v1 | `POST /openai/v1/chat/completions`, `/embeddings`, `/responses`; `GET /openai/v1/models`; Responses lifecycle routes | `model` in body routes to a deployment; optional `api-version=v1|preview` |
| Azure AI Model Inference | `POST /models/chat/completions`, `/embeddings` (+`?api-version=2025-04-01`) | text-only model serving; `extra-parameters` is an explicit request header |
| Content Safety | `POST /contentsafety/text:analyze`, `text:shieldPrompt`; blocklist CRUD (+`?api-version=`) | 2024-09-01 shapes |
| Azure AI Language PII | `POST /language/:analyze-text?api-version=2026-05-01` | `PiiEntityRecognition` only; accepts `Ocp-Apim-Subscription-Key` |
| Management | `GET /foundry/health`, `/startup`; `/foundry/management/{status,deployments,semantic-cache,content-safety}` | admin-key gated; cache flush via `DELETE` |
| Route list | `GET /openapi.json` | generated, unauthenticated; routes and path parameters only, not Azure's specification |
| Management resources | `PUT`, `GET`, `DELETE /foundry/management/{deployments,content-filters,blocklists}/{name}`, `/blocklists/{name}/items/{item_id}` | admin-key gated; config-file body shape; process-local ([ADR 0002](docs/adr/0002-runtime-writable-management-resources.md)) |
| Deployment rate limits | `tokens_per_minute`, `requests_per_minute` on a deployment; `GET /foundry/management/rate-limits` | 429 with `Retry-After` and `x-ratelimit-*` headers; off unless set ([docs/RATE-LIMITS.md](docs/RATE-LIMITS.md)) |
| Fault rules and reset | `GET`, `PUT`, `DELETE /foundry/management/faults`; `POST /foundry/management/reset` | admin-key gated; inject 429/500/503 and latency per deployment, return to the config file's state ([docs/FAULTS-AND-RESET.md](docs/FAULTS-AND-RESET.md)) |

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

One JSON file describes the resource — deployments, content filter
policies, blocklists, semantic cache, auth keys:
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
expiry) and authorized against `auth.entra.role_assignments`, which maps a
principal to built-in role names such as `Cognitive Services OpenAI User`.
`auth.disable_local_auth: true` mirrors Azure's `disableLocalAuth` and
rejects every key. Both are off by default. Details, the role table and
error shapes: [docs/FOUNDRY-TERM-MAP.md](docs/FOUNDRY-TERM-MAP.md#keyless-auth-managed-identity).

`FOUNDRY_LATENCY_MS` overrides every deployment's simulated latency (useful
for making cache hits obvious in demos). An invalid config fails container
start with a line-item error rather than failing the first request.

## Pairing with the APIM simulator

Run the APIM-shaped gateway in front of this Foundry-shaped backend for the
full local story — subscription keys and `llm-token-limit` budgets at the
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
simulator, with a seven-check smoke, are owned and tested by the sibling, in its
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

## Container Hardening

Same posture as the sibling repo: non-root user, read-only root filesystem,
`cap_drop: [ALL]`, `no-new-privileges`, `tmpfs` scratch, healthcheck, and
Docker Hardened Image bases by default. To use upstream images instead:

```bash
cp .env.example .env
# uncomment PYTHON_BUILD_IMAGE / PYTHON_RUNTIME_IMAGE
```

If you stay on the defaults, authenticate once with `docker login dhi.io`.

## Development

```bash
make hooks        # install lefthook pre-commit/pre-push gates
make test         # pytest with branch coverage (gate: 75%)
make lint         # ruff format --check, ruff check, ty check, yamllint
make local-ci     # gitleaks, lint, test, compose-config, provider-check, verify-test (pre-push gate)
```

The Terraform provider in
[terraform-provider-foundrysim/](terraform-provider-foundrysim/README.md)
manages deployments, content filters and blocklists on a running simulator.
It needs Go; `make provider-check` runs its unit tests and `make
provider-testacc` its acceptance tests against a throwaway simulator.

The contract matrix gate (`tests/test_contract_matrix.py`) keeps
[contracts/contract_matrix.yml](contracts/contract_matrix.yml) and the
pytest `contract` markers in lockstep, so every documented behaviour has an
owning test.

## Further Reading

- Measured performance and repeatable profiling: [docs/FOUNDRY-PERFORMANCE.md](docs/FOUNDRY-PERFORMANCE.md)
- Scope and honest labels: [docs/SCOPE.md](docs/SCOPE.md)
- Model-serving contracts: [docs/MODEL-SERVING.md](docs/MODEL-SERVING.md)
- Semantic cache guide: [docs/SEMANTIC-CACHE.md](docs/SEMANTIC-CACHE.md)
- Content safety guide: [docs/CONTENT-SAFETY.md](docs/CONTENT-SAFETY.md)
- PII detection guide: [docs/PII.md](docs/PII.md)
- Azure vocabulary map: [docs/FOUNDRY-TERM-MAP.md](docs/FOUNDRY-TERM-MAP.md)
- Why this repo exists: [docs/adr/0001-simulate-the-services-apim-defers-to.md](docs/adr/0001-simulate-the-services-apim-defers-to.md)
- Why management resources are writable: [docs/adr/0002-runtime-writable-management-resources.md](docs/adr/0002-runtime-writable-management-resources.md)
- Terraform provider: [terraform-provider-foundrysim](terraform-provider-foundrysim/README.md)
- APIM pairing: [examples/apim-integration](examples/apim-integration/README.md)
