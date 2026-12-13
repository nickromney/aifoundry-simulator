# Microsoft Foundry simulator engineering review, 12 December 2026

Reviewed `1fb04386191370ed2dca65dc5a9b71e0629c7788` on main, after token
estimate admission. This is a baseline and an implementation handoff.
No application, test, dependency or fixture changes were made.
The [reproduction notebook](performance/review-2026-12-12.md) contains the
complete local probes, workload definitions and commands. The findings refer
to that revision even after individual fixes land.

[Fidelity](#how-to-interpret-fidelity) · [Recording cross-check](#recording-cross-check)
· [Baseline](#performance-baseline) · [Scored backlog](#opportunity-matrix-and-implementation-backlog)
· [Delivery and rollback](#implementation-sequence-and-release-checks)

## Executive assessment

Use this simulator for repeatable client and APIM exercises, particularly
error handling, streaming, retries and management drift. A green run gives
much less assurance about project-specific validation, strict output schemas,
real quota consumption, token counts, or interpreting moderation results.
There is no single service-wide measure of compatibility.

1. **Fix stale filtered replies and admission after a quota reduction first.**
   A newly blocked completion still came back on a cache hit. Three requests
   admitted under 3 RPM followed by a change to 1 RPM let three more through,
   reporting −3, −4 and −5 remaining. Both failures can make a gateway test pass
   for the wrong reason.
2. **Strengthen the evidence before expanding the API.** Reuse the captured
   project errors. Check types, multiplicity, event ordering and meaningful
   values. A recorded 1,536-element default embedding and a local 256-element
   one pass today's comparison.
3. **Optimise the paths that grow.** In-process p50 was 0.144 ms for plain
   chat. A 1,000-pattern text check took 6.545 ms. A page of 20 items copied
   8,000 dictionaries from a large conversation. At 4,000 turns the tuples
   storing shared history alone occupied 122.3 MiB. Those are better targets
   than changing frameworks or adding workers.
4. **Keep the default small and local.** The current design already avoids
   a model runtime, network store, frontend build and separate management
   database. No prospective speedup or image saving below has been measured.

## System boundary and evidence

[ADR 0001](adr/0001-simulate-the-services-apim-defers-to.md) puts the backend
in this repo and subscription policy in the sibling. The simulator adds its
own deployment limits per [ADR 0004](adr/0004-deployment-rate-limits.md).
[ADR 0002](adr/0002-runtime-writable-management-resources.md) keeps writes
process-local and config-shaped. [ADR 0003](adr/0003-optional-remote-model-adapter.md)
is a proposal. No remote model runs.

- `app/main.py:create_app` loads JSON eagerly and mounts the routers and static
  console. One Uvicorn worker owns one `app/state.py:AppState`. Reset reloads
  before swapping state, retaining uptime and signing keys. A worker pool
  would split quotas, histories, fault budgets, cache epochs and writes.
- `app/routes/inference.py:_v1_dispatch/_run/_answer` resolve a deployment,
  inject faults, admit, run the format handler, settle and log. Validation
  errors after admission count. Authentication and unresolved deployments
  fall outside this log. Its duration excludes the network and sending SSE.
  Repeated `request.json()` calls on valid bodies reuse Starlette's `_json`.
  `app/wire.py:arrival_tokens` does traverse text again when TPM is set.
- `app/generation.py:generate` runs the prompt check before lookup, waits on
  simulated latency only on generation, then builds, filters, annotates and
  conditionally stores. Chat with declared tools bypasses cache. Responses
  bypasses it and can store turns independently. Embeddings use their own
  runner. SSE replays a complete payload. Timing the first event cannot
  model actual generation or incremental moderation latency.
- The CLI, console and Go provider are clients. `app/management_resources.py:KINDS`
  already centralises four resource kinds. `tests/test_provider_contract.py`
  and the Go contract check agree on required fields, omitted defaults and
  nulls. They cannot establish plan/apply or ARM compatibility.

### How to interpret fidelity

The reference is externally observable behaviour. No Microsoft implementation
source or fresh cloud calls were used. “Recorded” below refers to the sanitised
11 December samples from one Sweden Central account behind a gateway,
including a project endpoint. “Documented” means the linked Microsoft pages
consulted on 12 December. “Observed” means a local probe or test on this tree.
A capture wins for that specific request and route. A conflict elsewhere stays
open. See [capture method](LIVE-CAPTURE.md) and [prior comparison](LIVE-COMPARISON-2026-12-11.md).

| Surface | Evidence and current boundary |
| --- | --- |
| Routing and model identity | [Microsoft v1 lifecycle](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle) makes the version optional and describes feature-specific previews. Local v1 accepts absent, v1 or preview. Deployment chat and Content Safety both answered 200 for `api-version=bogus`. Their gates check presence only. Language and legacy Model Inference have value lists. Keep legacy clients working in light of [SDK retirement](https://learn.microsoft.com/en-us/azure/foundry/how-to/model-inference-to-openai-migration). No recording establishes the exact unsupported-version error for these two routes. |
| Chat and Responses | Recorded chat answered with versioned model, null fingerprint and a default tier. Local deployment names, fixed fingerprint and optional chat tier support the pairing contract. The listed reasoning model has actual refusal rules and sampling defaults in `app/model_rules.py`. The question-mark heuristic and fixed spend are adaptations. The successful refusal comparisons for named parameters and unknown account deployments are useful. A blocked prompt gives chat 400 even with streaming, while streamed Responses returns a 200 refusal. These are captured examples, not evidence for every model or harm category. |
| Project and state | `ProjectEndpointAlias` drops the prefix. All names share one resource and store. Recorded effort `max` returned 400 via project and 200 via account. Both local paths accept it by explicit decision. [Responses REST](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/azureopenai/responses) describes input paging, previous IDs and conversation context. Local response input paging is deferred. [Microsoft's guide](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses) describes 30-day default response retention. Local lifetime is delete/reset/process exit. No live lifecycle or concurrent append contract was established. |
| Embeddings and semantic cache | [Embedding contract](https://learn.microsoft.com/en-us/azure/foundry/reference/rest/embeddings-create-embedding) includes token arrays and input limits. Local strings, reduced dimensions, float and little-endian float32 base64 cover a subset. Token arrays are explicitly refused. The feature hash is lexical. Lower thresholds are stricter per [APIM lookup policy](https://learn.microsoft.com/en-us/azure/api-management/llm-semantic-cache-lookup-policy). Placement in the simulator, per-deployment partitions, response reuse and diagnostic headers are local choices. Similarity scores do not predict Azure embeddings. |
| Rate limits | [Microsoft quota guidance](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota) describes actual input and generated tokens, burst evaluation and retry headers. The captured remaining-token deltas fit floor(text characters / 4), plus eight on chat, without answer cost. The simulator applies that observation broadly. A response-header delta alone cannot establish eventual accounting. Do not replace admission with either a maximum-output reservation or a usage-only rule. Short windows, prompt-only charging, cache refunds, validation charges and token reset timing remain adaptations. The recorded token 429 had retry 30 and reset 0. Embeddings 429, multi-turn charges and repeated refusals remain unverified. |
| Content Safety and Language | [Analyze Text 2024-09-01](https://learn.microsoft.com/en-us/rest/api/contentsafety/text-operations/analyze-text?view=rest-contentsafety-2024-09-01) documents 10,000 characters, severity selection and halting analysis on a blocklist hit. Local `analyze` implements these controls. The ARM fixture translates unattached resources. It demonstrates no deployment enforcement. `translate` folds disabled and annotate-only into off and loses direction for annotation lists. Integrated protected material and indirect attack detection remain gaps. [Language 2026-05-01](https://learn.microsoft.com/en-us/rest/api/language/analyze-text/analyze-text/analyze-text?view=rest-language-analyze-text-2026-05-01) includes explicit offset units and category exclusions. The local code-point and regex adaptations matter even with entirely correct category names. |
| Identity, tooling and portal | The no-key response has an exact fixture test. Two recorded role failures identify different data actions. Local signed-token tests cover role mapping and rotation with test keys. They do not verify tenant RBAC inheritance. `tests/test_openai_sdk.py` exercises the official Python client against ASGI, including retry and parsing. There is no project SDK or live APIM end-to-end proof here. `app/console/console.js` still calls chat in the playground and shows local utilisation under Quota. Portal observations are from the prior comparison only. |

Keep hosted agents, multimodal models, hosted tools, durable cross-process
storage, classifier quality and billing accuracy outside this work. The
[scope](SCOPE.md) distinguishes deliberate refusals from features for which
there is no route. A missing route need not have an Azure error envelope.

### Recording cross-check

I checked the original local captures read-only, separately from the
committed fixtures. Reapplying `scripts/live_fixture.py:capture`, burst
selection and length substitution to 34 Responses and 40 v1 reply files
reproduced both committed JSON objects exactly. `arm_fixture` reproduced
the six guardrail records in a temporary directory. These checks confirm
provenance within this checkout, without independently authenticating what
the gateway forwarded. The following aggregates require no private values.

| 12 concurrently launched attempts, reported limit 10 | HTTP 200 | HTTP 429 | Remaining requests on 200, sorted | Retry seconds on 429 |
| --- | ---: | ---: | --- | --- |
| Recorded project Responses | 11 | 1 | −1 through 9 once each | 6 |
| Recorded account chat | 11 | 1 | −1 through 9 once each | 6 |
| Local Responses, clock fixed | 10 | 2 | 0 through 9 once each | 6 each |
| Local chat, clock fixed | 10 | 2 | 0 through 9 once each | 6 each |

Both recorded 429s also reported −1. Both capture scripts launch the calls
in parallel. Filename order cannot tell us which arrived first. The
[local control](performance/review-2026-12-12.md#replay-the-recorded-burst-shape-locally)
uses the same text, output cap and limit, with no elapsed recovery. This
shows why matching one refusal cannot prove the admission algorithm. It
does **not** justify allowing an extra request or attributing the result to
a particular race. Keep deterministic admission and record burst counts
and header distributions as evidence under F2. This differs from C1, which
reproduces on serial, same-clock requests after a management change.

Five successful HTTP Responses streams had 9, 5, 21, 12 and 21 JSON
events respectively for project jailbreak, incomplete, ordinary, tool and
account ordinary streams. Each event label matched its JSON type, sequence
numbers ran consecutively from zero and none used DONE. The three chat
streams (cut, ordinary, tool) had 4, 15 and 10 JSON frames plus one DONE
each. The committed samples retain the JSON event data only. Preserve
these framing observations as offline tests without pinning text piece
counts. No raw headers, identifiers, credentials or customer text are
needed in a future regression fixture.

### What passing tests can hide

Run `check.py` in the notebook. These are positive controls for blind spots,
not mutations of the working tree.

- The matrix contains 53 supported and 59 adapted rows, including simulator
  operations. The route gate needs a successful marked call. The AST gate
  checks IDs and owner function names independently. Comparing exact
  file/function/ID triples found 297 declared and 327 literal marker triples.
  `tests/test_config.py::test_deployments_must_still_be_a_list` is listed for
  `CONFIG-VALIDATION` but marked `CONFIG-ZERO-RESOURCES`. Another 31 marker
  triples are absent from owner lists. Extra coverage can be legitimate.
- `tests/fixtures/live_responses.json` has 23 cases, `live_v1.json` 29,
  `live_guardrails.json` six top-level records including observations.
  `scripts/live_fixture.py:capture/clean/main` whitelists headers, collapses
  IDs by prefix, drops SSE framing and non-JSON lines including DONE, keeps
  one 429 per burst and substitutes a length for the large prompt. The
  committed artefacts cannot establish timing, ID relationships or exact raw streams.
- `tests/test_live_replies.py:fields/same_shape` unions array paths and drops
  selected subtrees. Two objects with an integer and boolean separately
  matched one object with null and a string. `test_streams_have_the_live_events`
  collapses **every** adjacent identical event type. In
  `tests/test_live_v1_replies.py:chunks_of`, 15 recorded chat frames reduce
  to five groups. Duplicating the final frame still passes that comparison.
  Other tests do check values, status, errors, terminal usage and specific
  headers. These controls isolate weaknesses in the comparators.
- The two broad “get a client error” loops in `tests/test_wire_types.py`
  assert only status below 500. They cannot distinguish silent acceptance.
  `tests/test_live_v1_replies.py:test_embeddings_have_the_live_shape`
  compares float length only when dimensions were requested. Its rate test
  moves the clock by ten seconds, avoiding the recorded double admission.
  The project missing-input and unknown-previous cases have no dedicated
  differential assertions. No-role fixtures also need direct comparisons.
- `scripts/benchmark_conversation.py:scrub` maps distinct IDs to one value
  per prefix and both numeric timestamp keys to `at`. It omits reasoning IDs,
  checks POST status but hashes sampled GET bodies without asserting status.
  A matching digest does not rule out consistently broken retrieval.
  `make golden-check` protects vectors, tie order, expiry, counters, events
  and flush for a small frozen workload. It says nothing about cloud parity.

## Performance baseline

Darwin 27.2 arm64, CPython 3.13.18, FastAPI 0.165.0, Starlette 1.10.0,
HTTPX 0.29.0, Uvicorn 0.55.0, uvloop 0.23.0, httptools 0.9.0, OpenAI
3.61.0. Local development environment unless labelled otherwise. Shared
machine, no CPU pinning. The simulator uses `examples/foundry.json` with
`FOUNDRY_LATENCY_MS=0` to exclude the deliberate 400 ms delay. Synthetic,
closed-loop tests. All percentiles are milliseconds. CPU is process user
plus system time. Peak RSS is a process high-water mark, never a per-request
allocation or evidence of a leak. Separate cProfile runs identify work only.

### Startup and existing workloads

Hyperfine, three warmups and ten fresh processes, warm filesystem caches.
`import app.main` includes eager app construction and interpreter exit.
Mean wall 226.0 ± 10.3 ms, mean CPU 222.7 ms, mean peak 59.9 MiB. Wall
samples were 226.1, 221.1, 225.7, 223.9, 215.2, 213.2, 245.5, 222.7, 242.0,
224.9. The entire 5,000-embedding script averaged 171.4 ± 18.8 ms, 165.7 ms
CPU, 30.9 MiB. Neither is time to first HTTP success.

`scripts/benchmark_foundry.py`, median of each metric over three processes,
20 internal warmups. Nearest rank. CPU seconds include launch, seeding and
exit, rounded by macOS time. Throughput and percentiles exclude those costs.
The embedding case still seeds 128 entries. Hits probe the first inserted
vector. Misses use a zero vector that the real embedder never emits. Both
assert the branch. Neither measures embedding a query, storing nor routing.

| Workload | n | p50 | p95 | p99 | ops/s | CPU s | Peak MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Varying ID, 256 dims | 5000 | .02196 | .02408 | .02754 | 44648 | .15 | 30.84 |
| Hit 1 | 300 | .00404 | .00421 | .00437 | 242874 | .03 | 29.00 |
| Hit 128 | 300 | .43242 | .48892 | .60142 | 2294 | .17 | 30.38 |
| Hit 512 | 300 | 1.74787 | 1.90033 | 2.82479 | 565 | .61 | 34.78 |
| Miss 1 | 300 | .00400 | .00413 | .00458 | 247951 | .03 | 29.00 |
| Miss 128 | 300 | .43492 | .48450 | .69883 | 2276 | .18 | 30.38 |
| Miss 512 | 300 | 1.76417 | 1.89567 | 2.51717 | 563 | .63 | 34.77 |

In `scripts/benchmark_conversation.py`, each POST sends **one new turn and
an ID**. The server reconstructs history. The script's opening description
can be misread as full history crossing the wire. One unprofiled process per
mode, 2,000 POSTs, floor index on n−1, reported 94,443 final total tokens in
both modes. Seconds and turns/s use summed POST durations, excluding digest
and periodic reads. CPU includes those reads, hashing and startup.

| Link | POST s | p50 | p95 | p99 | turns/s | CPU s | Peak MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Conversation | .767 | .373 | .581 | .777 | 2608 | 1.14 | 107.0 |
| Previous response | .726 | .350 | .520 | .873 | 2755 | 1.05 | 105.6 |

Both digests repeated under profiling. These supersede the historical
timing reference **for this revision only**. The wire contract has changed
since the [December 10 measurements](FOUNDRY-PERFORMANCE.md).

- Conversation `e453b184768742cbeb45a8ec2fd3259df61244fe2bcb8162b14800eaf06a8805`
- Chain `c5498314354a30058158f4fddf9384f3c05cdf98ff16e8911326bacb15a8d8f1`
- Golden SHA-256 `aed99db0beece78ba9a76cfbfa07c52fa05392ad0541af56c696e5fb4b350021`

### Request path and configuration scaling

`probe.py load`, three fresh processes, per-column medians. 10 warmups,
200 sequential calls per row. HTTPX ASGI transport includes request building
and body consumption on the same process as the app. CPU ms/op includes
assertions and loop overhead. Peak is cumulative in row order. Text checks
use no-match patterns, one populated list and normal category checks.
Cache hits use one genuine chat miss then directly seed same-option distractors.
The hit header is checked. PII has one document and one email. The log has
1,000 synthetic records. These are short samples. Hit-512 p99 reached 8.72 ms
in one process.

| Request | p50 | p95 | p99 | req/s | CPU ms/op | Peak MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Plain chat | 0.144 | 0.159 | 0.259 | 6436 | 0.155 | 63.1 |
| Unstored Response | 0.150 | 0.167 | 0.273 | 6377 | 0.156 | 63.4 |
| Log limit 1 | 0.304 | 0.332 | 0.410 | 3232 | 0.309 | 63.8 |
| Log limit 1000 | 2.247 | 2.393 | 2.523 | 442 | 2.258 | 77.6 |
| PII 37 chars | 0.145 | 0.151 | 0.246 | 6633 | 0.151 | 77.6 |
| PII 5007 chars | 0.450 | 0.466 | 0.589 | 2196 | 0.455 | 78.9 |
| Embed 16 chars | 0.154 | 0.161 | 0.234 | 6315 | 0.158 | 79.0 |
| Embed 1024 | 0.305 | 0.314 | 0.404 | 3236 | 0.309 | 79.2 |
| Embed 8192 | 1.387 | 1.489 | 1.599 | 712 | 1.403 | 79.2 |
| 32 × float | 0.842 | 0.892 | 0.989 | 1174 | 0.850 | 79.6 |
| 32 × base64 | 0.656 | 0.705 | 0.884 | 1500 | 0.666 | 79.6 |
| Chat hit 1 | 0.187 | 0.198 | 0.307 | 5131 | 0.195 | 79.6 |
| Chat hit 128 | 0.632 | 0.702 | 0.851 | 1560 | 0.640 | 80.8 |
| Chat hit 512 | 1.985 | 2.178 | 2.521 | 496 | 2.013 | 85.1 |
| 1 literal × 32 chars | 0.149 | 0.164 | 0.241 | 6466 | 0.154 | 85.2 |
| 1 literal × 8192 | 0.741 | 0.864 | 0.953 | 1326 | 0.752 | 85.2 |
| 1000 literals × 32 | 0.214 | 0.544 | 0.667 | 3351 | 0.287 | 85.4 |
| 1000 literals × 8192 | 3.027 | 5.717 | 6.817 | 292 | 3.368 | 85.4 |
| 100 regex × 32 | 0.177 | 0.193 | 0.246 | 5478 | 0.182 | 85.4 |
| 400 regex × 32 | 0.407 | 0.475 | 0.599 | 2383 | 0.419 | 85.4 |
| 520 regex × 32 | 3.572 | 3.820 | 4.070 | 277 | 3.603 | 85.4 |
| 1000 regex × 32 | 6.545 | 7.159 | 8.121 | 150 | 6.646 | 85.4 |

Additional single-process controls from `extra.py` (p50/p95/p99 in ms).

- `load_config` from a warm file with 1/100/1,000 chat deployments and one
  embedding target took .045/.081/.103, .484/.638/.795 and 4.497/4.933/6.162.
  Startup cost in the demo is mainly imports. Reset reads the file
  synchronously. No evidence supports adding async config plumbing.
- Real nonzero miss, threshold zero, 128 entries, 8/256/1,536 dimensions
  took .046/.049/.052, .404/.437/.464 and 2.403/2.531/3.520. Both dimensions
  and matching entry count matter.
- 8,192 lowercase characters at 256 dimensions took 1.178/1.264/1.302
  repeated and 4.078/4.482/5.387 seeded high entropy. The 1,024-slot feature
  cache saw 4 versus 848,197 misses including warmup. Keep the bounded cache.
  Repeated `abcd` alone is a favourable workload.
- Replacing the last 100 item IDs at total sizes 100/400/520/1,000 took
  .108/.534/.730/1.593 ms p50. `app/blocklists.py:put_items` does a linear
  `_index_of` per item. Profile write-heavy deployments before indexing.

### Retention and tail latency

`probe.py state` versus `nostore` sent 4,000 two-message turns to one
conversation per process. Both modes still append conversation entries.
After collection, summing shallow sizes isolates the response contexts
from shared message dictionaries.

| Turns | References | Tuple bytes | Peak MiB stored | Peak MiB store false |
| ---: | ---: | ---: | ---: | ---: |
| 500 | 250500 | 2024000 | 67.4 | 63.9 |
| 1000 | 1001000 | 8048000 | 75.2 | 65.2 |
| 2000 | 4002000 | 32096000 | 107.1 | 68.1 |
| 4000 | 16004000 | 128192000 | 221.5 | 71.9 |

`soak` versus `stateless` used **independent** short Responses. Each of five
blocks included ten warmups and 4,000 timed calls. At 4,010 through 20,050
records, peaks were 79.5, 94.1, 108.1, 123.1 and 139.2 MiB. With storage off,
zero records and 63.7 MiB throughout. The log held 1,000 throughout both.
Final stored block .153/.179/.367 ms, 5,827/s, .171 CPU ms/op. Reset left
zero responses and the old state weak reference cleared after collection.
This is reachable state growth. High-water RSS cannot show memory returned
to the OS. This was a request-count test, not a multi-day soak.

`pages` read the newest 20 after seeding 20/2,000/8,000 items without stored
Responses. One run gave .142/.230/.448, .295/.327/.397 and .687/.906/10.519
ms. Throughput 4,990/2,957/976 per second. At 8,000, six generation-2
collections took up to 11.18 ms including warmups. A diagnostic repeat with
cyclic collection suspended gave .521/.591/.682 ms. Another GC-on run gave
13.636 ms p99. Collection contributes to the tail. The entire list is still
copied either way. Leave GC enabled.

### Loopback HTTP and concurrency

`net.py 64 split`, one Uvicorn subprocess, one reusable HTTPX client per
worker, HTTP/1.1 over loopback. Each worker warms ten times then waits for
the full response before the next request. One sample, 960 timed requests
per cell except 320 embedding batches. First health success 293.1 ms
including client creation and polling. Server CPU 2.335 user + .221 system
seconds for the whole run including startup and warmups, peak 66.8 MiB.
No new connections during timed intervals. Values are p50 / p95 / p99 ms
followed by req/s. SSE tests include the terminal sentinel.

| Path | 1 worker | 8 workers | 32 workers |
| --- | --- | --- | --- |
| Plain chat | .434 / .500 / .704 · 2248 | 2.189 / 2.567 / 2.977 · 3580 | 7.956 / 8.836 / 9.653 · 3987 |
| SSE chat | .496 / .534 / .695 · 2000 | 2.427 / 2.802 / 3.302 · 3241 | 9.704 / 16.551 / 32.768 · 2888 |
| One-entry hit | .485 / .550 / .698 · 2025 | 2.264 / 2.646 / 2.732 · 3477 | 8.390 / 9.442 / 9.880 · 3785 |
| 32 float embeddings | 1.082 / 1.131 / 1.180 · 922 | 5.400 / 10.813 / 10.876 · 1288 | 23.917 / 25.752 / 48.151 · 1276 |

**Counterexample to a server bottleneck.** An initial shared-client chat
run gave 592/s at 32. In four traced runs with idle limits 20/64/64/20,
32-way chat gave 638/626/678/771 per second and p99
246.503/256.865/229.444/206.983 ms with zero timed TCP opens. Health readiness
was 241.8–244.9 ms. Profiling only the client at 32 showed HTTPcore
`_assign_requests_to_connections` taking 2.248 cumulative of 3.146 s,
2,400,750 `connection.is_idle` calls and 97,627 polls. Separate clients
had 1,920 polls in .847 profiled seconds. The shared pool scans connections
on request assignment and release. Raising its idle limit did not remove
the cost. This experiment changes the load generator. It establishes
neither an application speedup nor saturation capacity. The older HTTP
report used a different client path. Repeat with a second driver before
claiming regression or tuning transport.

### Distribution and cold-start controls

The [Dockerfile](../Dockerfile) already uses a separate builder, a frozen
runtime sync without the project or dev extra, selected copies and a non-root
runtime. The Go provider, tests, OpenAI SDK and uv binary are absent from
those copies. Keep the [Compose](../compose.yml) read-only filesystem and
loopback binding. `git ls-files app` totalled 416,580 bytes. The inspected
local arm64 tag `e632ca64e6f0` was 180,419,017 bytes per Docker, created
09:33 UTC before the 09:35 admission commit. This is a local size reference
only. It establishes neither HEAD image size nor compressed transfer size.

The frozen runtime installed 23 distributions, 27,892,933 file bytes
excluding pyc on Darwin. Cryptography 11,011,288 bytes, pydantic-core
4,863,932 and uvloop 4,377,511 dominate. The lock contains 55 package records
including the project and dev tools. The [December 7 assessment](dependency-exposure-assessment-2026-12-07.md)
predates later test dependencies. Never extrapolate the 132 MiB development
tree to Linux or remove signed-token support on that basis.

Fresh runtime import with bytecode writes disabled averaged 723.9 ± 168.8
ms wall, 644.4 ms CPU, 63.3 MiB peak. One import trace showed FastAPI 367 ms
and `app.auth` 192 ms cumulative within 662 ms, including HTTPX 115 and JWT
64 ms under auth. Development trace was 143 and 76 within 284 ms. Host load,
optional imports and pyc state differ. To isolate bytecode availability,
ten alternating same-runtime pairs with redirected cache roots measured
median wall/CPU 428.8/383.9 ms populated versus 1,300.0/1,098.5 ms empty.
Populated won all ten. The cache occupied 9,071,736 file bytes **including
stdlib**. This intentionally extreme control also changes stdlib cache
availability. It cannot predict precompiling just the app or a DHI layer.

## Opportunity matrix and implementation backlog

Scores are prioritisation judgements. Impact 1 means a niche nuisance and 5
a broken central contract or large scaling cost. Confidence 1 means an
untested hypothesis and 5 a reproduced cause. Effort 1 means a local edit
and 5 a redesign across interfaces. Score = impact × confidence ÷ effort,
rounded to two decimals. Scores order work within a class. Safety of results
and test dependencies take precedence. Speculation below 2 stays parked.
Each ID below has a corresponding reproduction and acceptance test.

| ID | Class and opportunity | Impact | Confidence | Effort | Score |
| --- | --- | ---: | ---: | ---: | ---: |
| C1 | Correctness · enforce reduced RPM | 5 | 5 | 1 | 25 |
| C2 | Correctness · invalidate filtered answers | 5 | 5 | 2 | 12.5 |
| C3 | Correctness · reject malformed query limits | 2 | 5 | 1 | 10 |
| C4 | Correctness · validate nested schema shapes | 4 | 5 | 2 | 10 |
| F1 | Fidelity · correct the contract guide and console labels | 3 | 5 | 1 | 15 |
| F2 | Fidelity · make fixture comparisons discriminating | 5 | 5 | 2 | 12.5 |
| F3 | Fidelity · validate embedding input and dimensions | 4 | 5 | 2 | 10 |
| F4 | Fidelity · honour response input paging | 4 | 5 | 2 | 10 |
| F5 | Fidelity · expose project error differences | 4 | 5 | 2 | 10 |
| F6 | Fidelity · strict schemas and completion budgets | 5 | 4 | 3 | 6.67 |
| F7 | Fidelity · Language index and exclusion semantics | 3 | 5 | 3 | 5 |
| P1 | Preserve behaviour · lower literal haystack once | 4 | 5 | 1 | 20 |
| P2 | Preserve behaviour · retain compiled blocklist patterns | 5 | 5 | 2 | 12.5 |
| P3 | Preserve behaviour · limit item copying to the page | 4 | 5 | 2 | 10 |
| P4 | Preserve behaviour · defer refusal construction | 2 | 5 | 1 | 10 |
| P5 | Preserve behaviour · project flat request records | 2 | 5 | 1 | 10 |
| P6 | Preserve behaviour · share history prefixes | 5 | 5 | 4 | 6.25 |
| P7 | Preserve behaviour · count unfiltered prompt length | 4 | 4 | 3 | 5.33 |
| P8 | Preserve behaviour · test ordered norm reduction | 2 | 4 | 2 | 4 |
| S1 | Experiment · bounded reuse of a scan winner | 4 | 3 | 3 | 4 |
| S2 | Experiment · bytecode or optional imports | 3 | 3 | 3 | 3 |
| S3 | Experiment · opt-in state budget | 4 | 3 | 4 | 3 |
| S4 | Experiment · separate key-only distribution | 2 | 2 | 4 | 1 |

### Correctness fixes

Use [check.py](performance/review-2026-12-12.md#checkpy) for each sequence.
These change observable failures. Give each its own regression test and
review the wire delta separately from any optimisation.

- [ ] **C1.** In `app/rate_limits.py:RateLimiter.admit`, equality with zero
  misses negative headroom after a PUT. The current tests only raise RPM.
  Treat a configured non-positive remainder as exhausted, preserving the
  unlimited sentinel, fractional recovery and debt. Freeze the clock as in
  `tests/test_rate_limits.py`. After three admissions at 3 RPM, PUT 1 and
  require 429 until a slot really fits. With existing debt rules the wait is
  180 seconds, including the next slot. Assert the boundary at 179/180, the
  combined TPM wait, unchanged debt on refusal, shorter windows and the
  existing −1 header at ordinary exhaustion. Decide how to present larger
  negative refusal counts explicitly. Do not clamp debt to the new quota.
- [ ] **C2.** `app/generation.py:generate` returns a finished hit before the
  output check. `app/management_resources.py:_store_content_filter` and
  `app/blocklists.py:Blocklists.put_items/remove_items` change those rules
  without advancing the cache epoch. Prime “Return pong.”, attach
  `demo-blocklist` on output, then add “Simulated completion” to it. The
  same request still returns hit/stop. Flushing gives miss/content_filter.
  Toggling just the attachment reproduces it too. After successful policy
  or item mutations through **either** management or Content Safety, reuse
  `SemanticCache.flush` at the shared write boundary. This costs unrelated
  warm entries but invalidates in-flight tickets too. Avoid a second policy
  engine on hits. In `tests/test_semantic_cache.py` repeat for annotation,
  removal, failed writes, SSE and the delayed miss race. Next request must
  reflect new rules, rejected writes must retain valid hits, stale tickets
  must be discarded and blocked answers must stay out of cache. Preserve the
  prompt check before every hit. Define the in-flight answer as belonging to
  the old request, consistent with deployment flushes.
- [ ] **C3.** `app/routes/inference.py:v1_list_conversation_items` and
  `app/routes/management.py:requests_read` both use `isdigit()` then `int`.
  A superscript two passes the former and raises in the latter. Both returned
  500. Share a small bounded decimal parser or handle conversion errors in
  both. Keep 400 versus 422, valid boundaries 1–100 versus 1–1,000, default
  limits, error precedence and existing leading-zero behaviour. Test blank,
  superscript, overlong decimal, negative and valid values in the route
  suites. Assert status and envelope, not just absence of exceptions.
- [ ] **C4.** `app/wire.py:parse_format/parse_tools` check object shells.
  `app/tools.py:schema_instance` looks up members of `required` as dict keys.
  An object in that list yielded a 500 on Responses. Validate member types
  recursively at the shared wire boundary, including function parameters
  and referenced definitions. Bound traversal and handle cycles. Use
  `tests/test_tools_and_state.py` for chat, Responses and tool-choice cases.
  Require named 400 errors before output or storage, including streamed
  requests. Preserve accepted non-strict examples and the helper's deliberate
  fallback tests until the strict contract is separately specified.

### Fidelity changes

- [ ] **F1.** Reconcile [README](../README.md), [model serving](MODEL-SERVING.md),
  [scope](SCOPE.md), [term map](FOUNDRY-TERM-MAP.md) and [cache guide](SEMANTIC-CACHE.md)
  with `app/model_rules.py:reasoning_model/served_model`,
  `app/pipeline.py:_ChatWire.cache_options` and `app/engine.py:estimate_tokens`.
  Deployment identity still routes. The underlying model now selects rules
  and a version changes response headers. Usage is estimated. Cache options
  also include format, tier and effort. Label version presence checks, qualify
  “every recorded request”, and mark the obsolete no-chat-capture paragraph
  in the [live comparison](LIVE-COMPARISON-2026-12-11.md). Add a dated ADR
  0004 amendment for the provider fields already in
  `terraform-provider-foundrysim/internal/provider/resources.go`. Its proposed
  status needs a maintainer decision. Correct `app/console/console.js:pageQuota`
  and the deployment edit help that still describe a fixed RPM reset. Show
  time to full recovery separately from next admission. Verify against
  `tests/test_reasoning.py`, `test_rate_limits.py`, `test_console.py` and
  `test_provider_contract.py`. No routing, admin or schema change required.
- [ ] **F2.** In `tests/test_contract_matrix.py` require each listed owner
  to carry its ID, allowing extra marked tests. In the two live reply suites,
  compare stable scalar types, array positions, finish reasons, header
  presence and IDs within a stream. Collapse only consecutive delta pieces
  of the same item and index. Assert one terminal event, sequence continuity
  and reconstruct text/arguments. Reject both planted mismatches in
  `check.py`. Keep per-route exclusions for volatile fields. Give all 23+29
  captures a test or a named exclusion with a reason. Include both recorded
  no-role actions with synthetic local identities. Preserve sanitisation.
  Add offline framing tests, then improve future capture parsing with stable
  per-ID pseudonyms and explicit terminal markers. Check sampled GET statuses
  and ID linkage in `scripts/benchmark_conversation.py:run/scrub` separately
  from the historical digest. More exact checks must still tolerate valid
  differences in chunking and generated text.
- [ ] **F3.** `app/pipeline.py:_validate_embeddings_body` accepted an empty
  string, a mixed array containing one and 2,049 nonempty strings, returning
  1, 2 and 2,049 vectors. Reject empty text and over-2,048 input arrays on
  the documented v1 surface before building vectors. Cover 2,048/2,049 with
  small dimensions and check indexed errors, order and both encodings in
  `tests/test_embeddings_api.py`. Preserve the embedder's internal empty unit
  vector and existing APIM demo width. Configure the replay deployment at
  1,536 for the recorded model and compare **all** vector lengths, base64
  decoding and indices. Explicitly separate the 256-dimension demo. Token
  limits and exact Azure error wording need further evidence. Avoid treating
  characters as exact tokens or changing legacy routes by accident.
- [ ] **F4.** `app/routes/inference.py:v1_response_input_items` ignores query
  options. With 21 inputs and `limit=1&order=desc` it returned 21 and
  `has_more=false`. Implement the documented default 20, range 1–100, order,
  before and after over the immutable stored input sequence. Share cursor
  logic with P3 where semantics match. Confirm default ordering and conflicting
  cursors separately. Test SDK traversal, empty edges, invalid/missing IDs,
  first/last IDs and no gaps/duplicates. Keep conversation items distinct
  from the response's submitted inputs. Update the deferred label. Clients
  assuming unlimited lists will need pagination.
- [ ] **F5.** Replay `live_responses.json` through the project prefix.
  Missing input gives null code versus recorded `missing_required_parameter`.
  Unknown previous ID gives `previous_response_not_found` versus
  `invalid_payload` with details. Unknown deployment matches 404 and code but
  omits recorded null param and request ID. Add explicit paired tests around
  `app/main.py:ProjectEndpointAlias`, `app/responses.py:response_input_entries`
  and `run_responses`. Initially assert documented divergences. If project
  parity is required, retain one route-origin flag before rewrite and map
  only evidenced errors. Preserve account behaviour and the deliberate
  effort-max exception. No evidence supports adding project isolation here.
- [ ] **F6.** [Microsoft structured output guidance](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/structured-outputs)
  requires a restricted schema, property order and closed objects.
  `parse_format` discards strictness. Reversed `required` order returned
  `{"a":0,"z":""}` for properties z,a. Unsupported `minItems:9` yielded
  200 and an empty array, explicitly pinned at helper level. Apply a strict
  subset check before generation, reject unrepresentable schemas by name,
  and preserve property order. Exclude strict formats from caching until key
  ordering is preserved because `sort_keys=True` can alias different orders.
  Test strict and legacy modes separately. In a second change address
  `app/engine.py:chat_completion_payload/responses_payload`. Budget 1 yielded
  complete JSON with 17 tokens or a complete function call with 4 on both.
  [Chat completion limits](https://learn.microsoft.com/en-us/azure/foundry/openai/latest)
  include reasoning. Scope already exempts structured text from truncation.
  Decide how to signal incomplete output and capture the exact tool-stream
  boundary before asserting parity. Require usage within the local cap and
  no completed, executable partial call, including SSE and retrieval. Keep
  deterministic valid output for ample budgets and plain-text stop rules.
- [ ] **F7.** `app/routes/language_api.py:analyze_text` ignores explicit
  `stringIndexType` and `excludePiiCategories`, as [PII.md](PII.md) acknowledges.
  For “😀 a@example.com” the requested UTF-16 offset was 2 instead of 3.
  Excluding Email still reported it. Keep internal code-point spans for
  `app/pii.py:redact`, convert wire offsets and lengths at the edge, and
  apply supported exclusions before redaction. Explicitly refuse unsupported
  modes or document defaults without claiming Unicode 8 grapheme equivalence.
  Test astral and combining text, overlaps, mixed documents, exclusion
  precedence and JSON masking in `tests/test_language_pii.py`. Avoid a new
  segmentation dependency solely for the default.

### Behaviour-preserving optimisations

Use the [diagnostic runs](performance/review-2026-12-12.md#diagnostic-runs)
for each ID. Times here are from cProfile. Cumulative times overlap. These
are **costs to target**, never estimates of saved wall time.

- [ ] **P1.** `app/content_safety.py:match_blocklists` lowercases the same
  input for every literal. At 1,000 literals × 8,192 characters, 101,700
  string lower calls across the path took .088 of .186 s over 50 requests.
  Compute the lowered text once, lazily for the first literal. Leave
  `lower()` semantics, original item text, matching order and regex input
  unchanged. Test mixed lists, Unicode, multiple matches, halt and annotate
  in `tests/test_blocklists.py` and `test_content_safety_service.py`. Require
  one input conversion per nonempty literal pass, identical match arrays,
  lower large-list CPU and no material small-list regression. Do not retain
  a second large string across requests.
- [ ] **P2.** Regex cost jumps between 400 and 520 even for short ordinary
  terms. In `extra.py`, ten scans generated zero pattern compilations at
  400 versus 5,200 at 520. CPython's caches here have 512 and 256 slots.
  At 1,000 rules the full endpoint profile spent 1.400 of 1.481 s under
  `re._compile` with 50,650 compiler calls in 50 requests. Validation in
  `app/config.py:parse_blocklist_item` and `app/blocklists.py:put_items`
  compiles without search flags and discards the result. Keep an
  `IGNORECASE` search pattern with each installed regex, built through one
  helper on load and replacement. Preserve today's validation and atomic
  batch errors, never expose the object in payloads. Avoid an unbounded
  global cache. Test replacement, deletion, reset, mixed-case semantics,
  failure mid-batch and both mutation surfaces. Require zero steady-state
  blocklist recompiles, equal ordered results and lower p95 at 520 and 1,000.
  Report extra load time and RSS. This cannot bound arbitrary pattern
  matching time.
- [ ] **P3.** `app/response_store.py:ConversationStore.items` copies every
  dict under lock. `app/routes/inference.py:v1_list_conversation_items` then
  reverses, scans, slices and discards most. Single-item GET does the same
  full copy. At 8,000 items, `items` took .118 self of .189 s for 50 reads.
  Select indices and copy only returned dictionaries under the lock.
  Fetch limit+1 references for `has_more`. Use a directional scan for
  cursor/single lookup until profiles warrant an index. Preserve missing
  conversation precedence, first match in the requested direction,
  item IDs, ascending/descending ties and copy isolation. Test first,
  middle, last, deleted cursor and interleaved delete in `test_response_store.py`
  and route tests. Without a cursor, copied dicts must be bounded by page
  size independent of history. Recheck `pages` with GC enabled.
- [ ] **P4.** `app/rate_limits.py:RateLimiter.admit` constructs both refusal
  variants even on success. `extra.py` measured .0087 ms p50 for admission,
  settlement and headers with both limits, versus .0001 ms for the unlimited
  fast path. 5,000 successes produced 20,000 `_admission` calls and 15,000
  `dataclasses.replace` calls (.043 cumulative of .129 s). After C1 choose
  the failing dimension first and build only the selected refusal. Require
  zero refusal replacements on success, unchanged frozen-clock headers,
  longer-wait selection and existing tie preference for requests. Keep the
  lock and the single time sample. Reprofile a limited HTTP workload before
  assigning a user-visible benefit to this small helper.
- [ ] **P5.** The console reads to capacity in `app/console/console.js:readLog`.
  `app/request_log.py:recent` recursively converts flat scalar records.
  `log1000` spent .234 cumulative of .423 s in `_asdict_inner` for 50,000
  records. Return a fresh shallow projection of the approved scalar fields.
  Use one bounded snapshot for totals and recent rows if concurrency tests
  justify that separate change. Keep global totals on a filtered page,
  newest-first ordering, rounding, no prompts and independent return
  objects. A future nested field must not silently leak. Pin the field set
  in `tests/test_request_log.py`. Require no recursive asdict calls and
  lower full-log CPU, with unchanged single-row output and record cost.
- [ ] **P6.** `app/responses.py:run_responses` builds history, context, a
  message list and a list including the answer. `ResponseStore.put` keeps
  a tuple of that last list per response. Shared **objects** were already
  implemented. For two messages per turn, the remaining pointer count is
  2 × (1 + … + N) = N(N+1). First prototype immutable parent-plus-turn
  segments shared by descendants, traversed iteratively. Keep the parent
  context separate from its payload so deleting the parent still releases
  the payload. A conversation edit must fork the current view without
  changing any stored snapshot. Avoid a pointer to a mutable conversation
  or a chain of lookups requiring deleted IDs. Preserve message order,
  instructions exclusion, reasoning omissions, tool output, branch reads
  and `store=false`. Test old-ID continuation after delete, concurrent
  appends and a chain longer than Python's recursion limit. Replace the
  tuple-specific identity assertion only with equivalent sharing and
  isolation proofs. Require linear retained message references on append-only
  chains and conversations, smaller 4,000-turn peak and matching digests.
  Measure traversal CPU. Stop if the extra structure just moves cost into
  each read.
- [ ] **P7.** After P6, reprofile. `app/engine.py:prompt_text_from_messages`
  was called exactly 2,000 times, taking 2.369 of 4.060 s cumulative on
  conversations and 2.216 of 3.668 on chains. The prior double flatten is
  gone. Unfiltered Responses only needs the flattened text for
  `estimate_tokens`. Test carrying an exact character-count summary per
  immutable prefix instead of a running string. Include role labels,
  separators, multipart text, omitted null content, temporary instructions
  and trailing Unicode whitespace stripped at the end. Fall back to the
  existing full text whenever filtering or cache scoring needs it. Keep the
  last-user/tool selection and separate arrival estimate unchanged. Compare
  every turn against the original flatten-and-strip oracle on branches,
  deletions, empty content and multilingual messages. Require identical
  usage and digests and reduced long-turn CPU without extra retained text.
  A guessed token sum per message breaks rounding.
- [ ] **P8.** `app/embeddings.py:embed_text` still uses a Python generator
  for squared norm. At 5,000 embeds it generated 1,285,000 calls, .040 self
  with .097 cumulative under `sum` of .262 s. Try the existing ordered
  mapped multiplication idiom **only for the norm**. Preserve product order,
  Python float sum, sqrt, zero fallback and independent vectors. Compare
  bit patterns over dimensions, high entropy, Unicode, cancellation and the
  exact threshold test. Require lower CPU on the short and batch workloads.
  At 8,192 repeated characters `embed_text` took .208 cumulative of .269 s
  with 409,550 bucket calls. Norm work may matter little there. For 32 float
  inputs JSON encoding was .027 of .158 s including client encoding.
  Changing public encoding or adding a JSON library lacks justification.

### Experiments and decisions to defer

- [ ] **S1.** `app/semantic_cache.py:SemanticCache._lookup_locked` prunes
  and scans under one lock. At 128 entries both cache benchmarks made
  38,400 comparisons per 300 lookups. Ordered `sum` took .119/.145 s on
  hits and .127/.155 on misses. On the hit-512 endpoint the lookup took
  .108/.142 s cumulative, pruning just .001 s self. An options index would
  not help this same-option case. If a real trace repeats exact queries,
  test a single last-result slot per partition keyed by the exact query
  vector and options **after** expiry, invalidated on every membership
  change, epoch and reset. Reapply threshold, age, counters and events each
  time. Limit reuse to immutable owned inputs. Compare all-hit, alternating,
  varied options, cold misses, concurrent inserts and clock changes. Drop
  it if churn gets materially slower or entry ownership becomes complex.
  Do not return early on text equality or score zero. For 1,000 embedded
  catalog strings `extra.py` measured 885 zero self-distances, 89 slightly
  negative and 26 positive. At threshold zero exact text can miss and a
  later vector can beat zero. Preserve first ties and nearest miss distance.
- [ ] **S2.** Use the [startup control](performance/review-2026-12-12.md#runtime-footprint)
  to motivate a separate Linux experiment with and without compatible
  bytecode for imported dependencies. Keep interpreter version, source
  paths and image bases fixed. Measure image bytes, build time, time to
  health and first authenticated request. Separately profile deferring
  HTTPX/JWT imports in `app/auth.py:JwksCache._fetch/_verify_token` when
  Entra is disabled. Maintain eager validation when enabled. Check PEM
  cold read and key rotation with existing tests. Reject changes that move
  the delay to normal first requests or obscure missing dependencies.
  `.dockerignore` omits `mutants/` from its exclusions. This checkout has
  30 MiB there. Exclude it for broad contexts only if actual transferred
  bytes change. The Dockerfile never copies it into the final image.
- [ ] **S3.** Linear retained independent Responses remain after P6.
  Prefer `store=false`, DELETE or reset for disposable traffic today.
  If bounded use is needed, expose store counts first, then specify an
  opt-in budget for `app/response_store.py:ResponseStore/ConversationStore`.
  Reject or document eviction explicitly. A count cap alone does not bound
  bytes, and dropping parent IDs may retain history via descendants.
  Exercise both soak modes, large payloads, forks and conversations. Require
  default unchanged, a documented full-store outcome, stable bounded live
  allocation under the chosen workload and no silent loss of retained IDs.
- [ ] **S4, parked.** Removing cryptography could reduce one distribution
  but would require a second tested image and dependency path. Preserve
  the current keyless example, HTTP client and compiled transport. Revisit
  only with measured Linux layer pressure and a user need. Compare installed
  bytes and compressed layers, identical key-only smoke, explicit refusal
  to load Entra in a reduced image and full keyless verification elsewhere.

Keep the prior feature-hash LRU, ordered dot product, async SSE replay,
uvloop/httptools, shared message objects and once-per-generation flattening.
The prior threshold experiment rules out substituting `math.sumprod` without
a contract change. Neither a running flattened string, shared database,
new implementation language nor alternate framework is supported by this
profile. `app/auth.py:JwksCache.pem_key` and reset do synchronous I/O on
cold paths. No blocking external I/O was found on the measured demo-key
inference path. Key rotation and slow filesystems were not benchmarked.

## Implementation sequence and release checks

1. Freeze a candidate base and run the [notebook](performance/review-2026-12-12.md).
   Land C1–C4 with failing cases first. C1 precedes P4 and C2 precedes
   P2/S1. Record each intentional wire change. Avoid testing a new policy
   and a new optimisation in the same comparison.
2. F1/F2 establish what “compatible” means. Address F3 and F5 using existing
   fixtures. Specify the remaining intentional differences before F4/F6/F7.
   C3 and P3 can supply paging primitives for F4. Keep provider contract
   changes separate from data-plane ones.
3. Start with P1, P2 and P3 for large configurations, then P4/P5 for
   limited deployments and the console. Prioritise P6 earlier for users
   running long conversations. Measure P7 only after P6. P8 is independent.
   Treat S1–S3 as isolated experiments with a stop decision.
4. For each optimisation keep one lever per commit. Warm three processes,
   alternate baseline/candidate order over ten pairs, save raw JSON under
   `.run/`, compare per-pair CPU, wall, p50/p95/p99, throughput and peak RSS.
   Use the same locked dependencies, runner, CPU conditions and input order.
   For app-only comparisons use the benchmarks' `--app-root` against
   `git archive <base> app` extracted into an empty directory. Run the
   other probes from each corresponding repo root. Repeat under quieter
   conditions if rankings move. The validation repeat alone moved the
   512-entry miss median from 1.764 to 2.786 ms. Require a lower median
   target cost with a consistent paired direction, no unexplained tail
   or memory regression on controls and a new profile showing why.
5. Preserve order, tie choice, floating-point operations, seeded fault
   decisions, clock and ID relationships. Pin time and UUIDs or use a
   bijective ID mapping for new oracles. Compare statuses, selected headers,
   JSON types/values, raw SSE ordering, filters, usage, counters, TTL and
   state after mutations. Verify `make golden-check` and both history
   digests on the same wire contract. Never regenerate a golden to erase a
   difference. Review any intentional new oracle in a correctness commit.
6. Run `make local-ci` and the relevant named tests. Run `make mutation-gate`
   after changes to tools, rate limits, response store, request log or
   their tests. For management or provider changes run `make provider-testacc`.
   Regenerate with `make provider-contract` only when deliberately changing
   the schema and review its diff. Use isolated `make verify` or host-port
   `make smoke` before container claims. Confirm APIM fragment behaviour
   in its owning repo when changing a pairing invariant.

**Rollback.** Revert the isolated commit and any dependent changes in reverse
order. Keep the regression case and record why an experiment failed. For
runtime deployments restart an isolated instance from known config with
the prior image. Cache flushing or process replacement loses local state.
Do not reset a shared demo to roll back a benchmark. Re-run the affected
oracles and gate. If C2 must be withdrawn, disable caching for the affected
deployment or explicitly flush after policy changes pending a fix.

## Validation and remaining uncertainty

- `make local-ci` passed on this review. Gitleaks scanned history. Ruff,
  ty, shellcheck, yamllint, 883 Python tests at 96.67% combined statement
  and branch coverage, both Compose configs, Go formatting, vet and unit
  tests, and verification-skill tests passed. The Go results were cached.
  The separate 94-test documentation/live/SDK/golden selection and
  `make golden-check` passed. The Markdown link test includes untracked
  documents. Its external link targets are outside the local gate.
- Extracted the notebook, ran both repository benchmarks and diagnostic
  modes again, and verified the formatted probe ASTs against the originals.
  The network measurements used local Uvicorn. Pool-limit controls were
  run before adding the optional split/profile switches. The prepared
  dev environment was reused. An isolated runtime sync needed one missing
  locked wheel. The raw-recording cross-check depends on private local
  originals. Only its observations are portable. The notebook and proposed
  regression cases do not require those files. The final recording notes
  and burst probe were added after the full gate. The burst probe, Markdown
  tests, formatting and snippet syntax checks were run on the final text.
- No new Azure request, cloud provisioning, external write, fresh portal
  comparison, image build, container execution, gateway pairing, live
  identity provider, cross-platform run or dependency advisory scan.
  No claim about a running container. No management, provider, mutation
  module or test changes, so provider acceptance and mutation testing
  were outside the required gate. No optimisation was implemented.
- The remaining high-value evidence would be route-paired validation
  failures, timing of token accounting across multiple turns, partial
  function calls, embeddings throttling, active output policy changes
  and authorised harm-category and diagnostic-log captures. Follow
  [LIVE-CAPTURE.md](LIVE-CAPTURE.md) for any separately approved work.
  Avoid treating sparse captures as a universal model specification.
