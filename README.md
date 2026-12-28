# Local AI Foundry Simulator

Test code that calls Microsoft Foundry (formerly Azure AI Foundry) on your own
machine, with no Azure account and no cost. Your app keeps its official `openai`
client. Only the endpoint, the key and the deployment names change.

The simulator is one Docker container. It answers with Azure's routes, reply
shapes, errors and headers, but **no model runs in it**: a chat answer is an echo
of your question.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="diagrams/dark.svg">
  <img src="diagrams/light.svg" alt="Chat calls from your app go through a content filter and a semantic cache to a simulated model. Gateway policies call the content safety, PII detection and embeddings APIs.">
</picture>

The gateway is optional. Its policies run in Azure API Management or the separate
[apim-simulator](https://github.com/nickromney/apim-simulator), not here
([pairing](#pairing-with-the-apim-simulator)).

**Read on without installing anything:** [what it does and doesn't do](#what-it-does-and-what-it-doesnt)
· [what it looks like](#what-it-looks-like) · [a worked example](#a-worked-example)
· [how close it is to live Azure](docs/FIDELITY.md)
· [test your own app, or have an agent do it](docs/TESTING-YOUR-APP.md)

## What it does, and what it doesn't

Where Azure would use a model's judgement, you put a trigger in the prompt, such as
`[simulate:violence=6]`, to force the result you want to test.

| It does | It does not |
| --- | --- |
| Serve chat, Responses and embeddings, with streaming, tool calls and structured output | Run a model. Answers are echoes, tool calls need a trigger or `tool_choice`, and embeddings compare spelling, not meaning |
| Refuse a prompt with Azure's `content_filter` error, so you can test how your app copes | Moderate. Triggers, small wordlists and patterns decide, so harmful text can pass |
| Answer the Content Safety and Language PII calls that your app or gateway makes | Detect what Azure's trained models detect. PII is found by pattern, and names only by a trigger |
| Throttle with `429`, `Retry-After` and `x-ratelimit-*` headers, and fail on demand | Match your real quota, or count tokens as Azure does. `usage` is about a quarter of the characters |
| Check API keys and, if you turn it on, Entra tokens and roles | Issue tokens, or inherit Azure role assignments |
| Show each request in a web console, and reset to a known state | Keep anything after a restart |
| Cover only the APIs above | Host agents, hosted tools, images, audio, files, batches, fine-tuning or evaluations |

### How close is it to live Azure?

The replies were compared with one live Foundry account in Sweden Central in
December 2026, and tests replay those recordings. That covers `gpt-6.1-terra`,
`gpt-5.6-luna` and `text-embedding-3-small`, and no other model or region. The
sample deployments are set to `gpt-4o-mini`, which was not recorded: set a
deployment's `model` to `gpt-6.1-terra` to get that model's parameter rules.

- **A passing test here tells you** that your client sends valid requests, reads
  the replies and handles the errors.
- **It does not tell you** that your prompts, filter thresholds, quota or costs
  will work.

[docs/FIDELITY.md](docs/FIDELITY.md) compares the two area by area, says how each
fact is known, lists the differences still open, and ends with what to re-test on
Azure before you ship.

### When to use something else

| You want to | Use |
| --- | --- |
| Test your client, gateway policy, retries and error handling, offline and repeatably | This simulator |
| Judge answers, prompts, moderation or search quality | A real Foundry deployment |
| Get real generated text on your own machine | A local model server, such as [Ollama](https://ollama.com/) |
| Check one function that calls the API | A mock in your test suite |

## What it looks like

The simulator serves a web console at `/foundry/console/`. It is laid out like the
Foundry portal and follows your light or dark theme, as these pictures do. They show sample traffic,
with an extra rate-limited deployment, `gpt-limited`, that `make up` does not have.

**Send a prompt.** The answer is an echo. Sent again, it comes from the semantic
cache, with the cache headers shown.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/playground-answer-dark.png">
  <img src="docs/screenshots/playground-answer-light.png" alt="Playground: the same question sent twice. The first answer is a cache miss after about 400 ms, the second a cache hit after a few milliseconds. Both echo the question.">
</picture>

**See a refusal.** `[simulate:violence=6]` makes the content filter refuse, with
the error body Azure sends.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/playground-refusal-dark.png">
  <img src="docs/screenshots/playground-refusal-light.png" alt="Playground: a prompt carrying [simulate:violence=6] gets a 400 content_filter refusal, filtered for violence (high).">
</picture>

**Watch the traffic.** Each request is recorded with its outcome, tokens and time,
but never its text.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/operations-dark.png">
  <img src="docs/screenshots/operations-light.png" alt="Operations page: totals, charts of outcomes, tokens and latency, a row for each deployment and the newest requests, some answered, some filtered, throttled or failed.">
</picture>

**Run out of quota.** A deployment can have token and request limits, and answers
`429` when they are spent.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/quota-dark.png">
  <img src="docs/screenshots/quota-light.png" alt="Quota page: three limited deployments. gpt-limited has used 250 of 300 tokens and 10 of 10 requests, with the seconds until each is given back.">
</picture>

**Break things on purpose.** Fault rules delay, throttle or fail requests. Azure
has no equivalent.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/faults-dark.png">
  <img src="docs/screenshots/faults-light.png" alt="Faults page: three rules that delay, throttle or fail requests, how often each has fired, a form that adds a rule, and the JSON editor.">
</picture>

[docs/CONSOLE.md](docs/CONSOLE.md) shows every page.

## A worked example

You have an app that talks to Azure OpenAI. Point it at the simulator:

```diff
-AZURE_OPENAI_ENDPOINT=https://my-resource.openai.azure.com
-AZURE_OPENAI_API_KEY=<a real key>
+AZURE_OPENAI_ENDPOINT=http://localhost:8020
+AZURE_OPENAI_API_KEY=local-foundry-key-alpha
```

Then use your deployment's name as before. Here it is one from the simulator's
config file, such as `gpt-demo`. If your app signs in with Entra ID
(`DefaultAzureCredential`), use the key locally: the simulator can check tokens
but cannot issue them ([Auth](#auth)).

`make journey` runs such an app in Docker Compose. It is one Python file that uses
the official `openai` package, beside its own copy of the simulator. It walks nine
steps, checks each one, and prints what happened. This is part of a real run, with
some steps and lines left out:

```text
[1/9] First chat call
  answer : Simulated completion from 'gpt-demo'. You asked: "What is the capital of France?". [trimmed]
  usage  : 9 prompt + 45 completion tokens
  cache  : miss, 448 ms

[3/9] A near-identical question is a semantic cache hit
  cache  : hit, score 0.010153, 3 ms

[4/9] A harmful prompt gets the content filter's 400
  raised : BadRequestError, status 400, code content_filter

[5/9] Redact personal data before sending
  redacted: Please email [EMAIL-1] or ring [PHONENUMBER-2] about my order.

[8/9] An injected 429, survived by the SDK's own retry
  without retry: RateLimitError, status 429, retry-after 1 s
  with retry   : answered after 2 more 429s and 2.4 s (the SDK defaults to 2 retries)

All 9 steps did what they claimed.
```

[docs/JOURNEY.md](docs/JOURNEY.md) has all nine steps, with the code, the output and
what Azure would do instead. The app is
[examples/journey/journey.py](examples/journey/journey.py).

To write tests for your own app, or to have a coding agent do it, follow
[docs/TESTING-YOUR-APP.md](docs/TESTING-YOUR-APP.md). It lists how to force each case
and has two files to copy.

## Security Note

- Keep this stack local-only. Do not expose it to the internet.
- The `local-foundry-*` keys in this repository are intentional demo values
  for local examples and smoke tests.

## Quick start

You need make, [Docker](https://docs.docker.com/get-started/get-docker/) with
[Compose](https://docs.docker.com/compose/) and
[Buildx](https://docs.docker.com/build/), and
[uv](https://docs.astral.sh/uv/) for the smoke tests. The default base images
also need `docker login dhi.io` once; to avoid that, use
[public images](#container-hardening).

```bash
git clone https://github.com/nickromney/aifoundry-simulator
cd aifoundry-simulator
make prereqs
make up
make smoke
```

`make prereqs` says how to get anything missing, and `make help` lists every
command. Open the console at
[localhost:8020/foundry/console](http://localhost:8020/foundry/console/) with the
admin key `local-foundry-admin-key`. Stop the simulator with `make down`.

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

## Features by example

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
# x-semantic-cache-score: 0.010153  (cosine distance; threshold 0.1)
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

[CONFORMANCE.md](CONFORMANCE.md) is the evidence: every operation in Microsoft's
published API specifications, marked conformant, deviating or not implemented,
with the rule behind each deviation. `make conformance` regenerates it, and the
gate fails if the simulator no longer matches it.

## Surfaces

An Azure URL keeps its path and query string here: replace
`https://<resource>.services.ai.azure.com` (or `.openai.azure.com`,
`.cognitiveservices.azure.com`) with `http://localhost:8020`. Only `/foundry/...`,
`/openapi.json` and the index at `/` are the simulator's own.

| Surface | Path | Notes |
| --- | --- | --- |
| Azure AI Language PII | `POST /language/:analyze-text?api-version=2026-05-01` | `PiiEntityRecognition` only; accepts `Ocp-Apim-Subscription-Key` |
| Azure AI Model Inference | `POST /models/chat/completions`, `/embeddings` (+`?api-version=2024-05-01-preview`) | legacy: Azure retired its SDK and points callers to `/openai/v1`. Text-only model serving; the `extra-parameters` header changes nothing, as live |
| Azure OpenAI deployment-scoped | `POST /openai/deployments/{d}/chat/completions`, `/embeddings` (+`?api-version=`) | SSE streaming supported |
| Content Safety | `POST /contentsafety/text:analyze`, `text:shieldPrompt`, `text:detectProtectedMaterial`; blocklist CRUD (+`?api-version=`) | 2024-09-01 shapes |
| Deployment rate limits | `tokens_per_minute`, `requests_per_minute` on a deployment; `GET /foundry/management/rate-limits` | 429 with `Retry-After` and `x-ratelimit-*` headers; set high on two of the example's deployments, off on any that sets none ([docs/RATE-LIMITS.md](docs/RATE-LIMITS.md)) |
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
(printable ASCII, as a header carries it)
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
[Go](https://go.dev/doc/install), and Chromium for the console's tests:
`make test-console-browser` downloads it once.

| Command | Does |
| --- | --- |
| `make diagrams` | Draws the README diagram. Needs [D2](https://d2lang.com/) |
| `make fuzz` | Sends random requests to every route and random schemas through structured output, 5,000 new cases per check. `make test` runs the same 150 each time |
| `make hooks` | Installs the pre-commit and pre-push hooks. Needs [lefthook](https://lefthook.dev/) |
| `make test-console` | Uses the [console](docs/CONSOLE.md) in headless Chromium against its own simulator: refreshes, the playground, every form, and each page at desktop and phone width |
| `make lint` | Runs [ruff](https://docs.astral.sh/ruff/) (format and lint checks), [ty](https://docs.astral.sh/ty/), shellcheck and yamllint |
| `make local-ci` | Runs gitleaks, then `lint`, `test`, `test-console`, `compose-config`, `provider-check` and `verify-test` |
| `make conformance` | Sends requests built from Microsoft's [vendored API specifications](contracts/azure/README.md), judges every reply against them and rewrites [CONFORMANCE.md](CONFORMANCE.md). Takes seconds, offline; `make test` runs the same suite |
| `make journey` | Runs the [worked example](docs/JOURNEY.md) against its own simulator on port 8040 (`JOURNEY_PORT`), which stays up until `make journey-down`. Needs Docker; not part of `local-ci` |
| `make replay` | Builds the image, starts it on a free port and checks that it answers the recorded live requests as Azure did. Needs Docker; not part of `local-ci` |
| `make scan` | Builds the image and scans it and the Dockerfile with [Trivy](https://trivy.dev); fails on a HIGH or CRITICAL vulnerability that has a fix, a secret in the image or a Dockerfile misconfiguration. Writes the full report and a CycloneDX SBOM to `.run/scan/`. Needs Trivy and network access; not part of `local-ci` |
| `make screenshots` | Retakes the pictures in `docs/screenshots/`, light and dark, against a throwaway simulator on port 8022. Needs Docker, curl and Playwright's Chromium (`make test-console-browser`); not part of `local-ci` |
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

## Troubleshooting

| You see | Why, and what to do |
| --- | --- |
| `port is already allocated` or `address already in use` | Something else has port 8020. Run `FOUNDRY_PORT=8050 make up` |
| The build cannot pull from `dhi.io` | Run `docker login dhi.io`, or use [public images](#container-hardening) |
| 404 `Resource not found` | The path is wrong, or `api-version` is missing, too old or in the future. Azure answers the same |
| 404 `DeploymentNotFound` | `model` must be a deployment's name, such as `gpt-demo`, not `gpt-4o-mini` |
| 401 | Send a key from the config file: `local-foundry-key-alpha`. `/foundry/management/` takes the admin key instead |
| The same answer, `id` included | The semantic cache answered. Use `gpt-nofilter`, or flush the cache |
| Your changes are gone | Management writes last until a restart or a reset. Put them in the [config file](#configuration) |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md) and
[LICENSE.md](LICENSE.md).

## Further Reading

- **Start here:** [the worked example](docs/JOURNEY.md), [testing your app](docs/TESTING-YOUR-APP.md), [simulator or live Azure](docs/FIDELITY.md) and [the console, page by page](docs/CONSOLE.md)
- APIM pairing: [examples/apim-integration](examples/apim-integration/README.md)
- Architecture decisions: [docs/adr](docs/adr/)
- Azure vocabulary map: [docs/FOUNDRY-TERM-MAP.md](docs/FOUNDRY-TERM-MAP.md)
- Conformance to Microsoft's published contracts: [CONFORMANCE.md](CONFORMANCE.md)
- Content safety guide: [docs/CONTENT-SAFETY.md](docs/CONTENT-SAFETY.md)
- Faults and reset: [docs/FAULTS-AND-RESET.md](docs/FAULTS-AND-RESET.md)
- Measured performance and repeatable profiling: [docs/FOUNDRY-PERFORMANCE.md](docs/FOUNDRY-PERFORMANCE.md)
- Model-serving contracts: [docs/MODEL-SERVING.md](docs/MODEL-SERVING.md)
- PII detection guide: [docs/PII.md](docs/PII.md)
- Rate limits: [docs/RATE-LIMITS.md](docs/RATE-LIMITS.md)
- Scope and honest labels: [docs/SCOPE.md](docs/SCOPE.md)
- Semantic cache guide: [docs/SEMANTIC-CACHE.md](docs/SEMANTIC-CACHE.md)
- Terraform provider: [terraform-provider-foundrysim](terraform-provider-foundrysim/README.md)
