# Foundry performance evidence and repeatable workflow

Measured 2026-10-05 on macOS arm64, CPython 3.13.16. The baseline is the
frozen `4ee7f51` app tree, loaded with `--app-root .run/baseline`; the candidate adds only bounded feature
hash memoization. APIM source `3adc88e` supplied the workflow lessons, not the
performance claims. Foundation commit `4ee7f51` contains separate correctness
fixes; those do not participate in this embeddings-only workload.

## Workloads and baseline

`scripts/benchmark_foundry.py` measures embeddings with varying numeric IDs,
or semantic-cache hits/misses against a populated deployment partition.
Twenty internal warmups are excluded. Imports, setup, cache seeding, HTTP,
Docker and simulated model latency are excluded from request-loop metrics.
Peak RSS is process-wide, including startup. Hyperfine measures the whole
process and has a separate three-process warmup followed by ten measured runs.

| 5,000 embeddings | Before | After |
| --- | ---: | ---: |
| Hyperfine process mean | 288.7 ms | 174.1 ms |
| Operations/second, single unprofiled loop | 24,713 | 46,755 |
| p50 | 0.0403 ms | 0.0214 ms |
| p95 | 0.0442 ms | 0.0237 ms |
| p99 | 0.0496 ms | 0.0285 ms |
| Process peak RSS | 30.14 MiB | 30.31 MiB |

Whole-process time fell 39.7% in this experiment; the individual loop sample
increased throughput about 89%. Tail figures are single-run observations, not
aggregate confidence intervals. The machine was also running Docker work;
repeat under controlled load for capacity decisions. Neither metric is an
Azure performance claim or an HTTP latency promise. Short words and trigrams
repeat even when full prompts vary; high-entropy unique words may benefit less.

The initial cProfile run put `_bucket_and_sign` first by internal time
(0.032 of 0.092 seconds; 72,940 calls). Afterward, only 1,848 calls required
hash computation; embedding assembly and vector normalization now lead.
A separate 128-entry miss profile is dominated by ordered cosine dot products
(0.269 of 0.280 seconds). No dot-product/vector-search change was made: numerical
ordering and threshold edges need their own measured experiment and proof.

| Opportunity | Impact | Confidence | Effort | Score | Decision |
| --- | ---: | ---: | ---: | ---: | --- |
| Memoize pure feature hash by feature and dimensions | 3 | 5 | 1 | 15 | Implemented |
| Change ordered cosine accumulation/search | 3 | 2 | 4 | 1.5 | Deferred |

## Change: bounded pure feature-hash memoization

- Ordering preserved: word/trigram traversal and vector accumulation are identical.
- Tie-breaking unchanged: semantic cache lookup iteration is unchanged by this lever.
- Floating-point: identical; the cache retains only the original integer bucket
  and `+1.0`/`-1.0` sign, never a vector or accumulated result.
- RNG seeds: N/A; BLAKE2b remains deterministic, independent of Python hash seeds.
- Golden outputs: byte-identical generated JSON; SHA-256 verification passed.
- Key dependencies: exact feature text and dimensions. Values are immutable tuples;
  each embedding still allocates a fresh vector. No prompt-level memoization.
- Retention: 1,024 keys (8,192 since 2026-12-18, below); features longer than 128
  characters bypass retention.
  This bounds retained text as well as entry count and avoids holding huge words.
- Rollback: revert the isolated optimization commit, leaving the foundation intact.

`tests/test_embedding_hash_cache.py` independently calculates the baseline hash,
exceeds cache capacity, revisits evicted keys, varies dimensions, checks long-key
bypass and verifies output vector ownership. The committed golden covers empty,
case, whitespace, Unicode, punctuation, multiple dimensions, cache ties,
eviction, TTL boundary, counters/events and flush. It supplements the full
HTTP contract suite; it does not replace safety or streaming tests.

Raw unprofiled metrics and all ten Hyperfine samples are saved in
[performance/](performance/). The profile timing numbers above are diagnostic;
only unprofiled runs support timing comparisons.

## Reproduce and extend

```sh
make benchmark
BENCHMARK_SCENARIO=cache-hit BENCHMARK_ENTRIES=512 make benchmark
BENCHMARK_SCENARIO=cache-miss make profile
uv run --extra dev python -c 'import pstats; pstats.Stats(".run/foundry.prof").strip_dirs().sort_stats("tottime").print_stats(15)'
make golden-check
hyperfine --warmup 3 --runs 10 'uv run --extra dev python scripts/benchmark_foundry.py --requests 5000'
```

To reproduce the committed baseline, run `mkdir -p .run/baseline` then
`git archive 4ee7f51 app | tar -x -C .run/baseline`, and add
`--app-root .run/baseline` to the same benchmark/golden command.

For the next optimization, capture a fresh baseline and profile first; score
opportunities and implement one lever per commit. Preserve the golden fixture;
do not regenerate it to make a candidate pass. Store temporary profiles/results
in ignored `.run/`. Golden generation freezes clock/IDs rather than stripping
fields that may matter. `--app-root /path/to/archived-source` inserts that source
before imports and verifies `app.__file__`, avoiding APIM's editable-install trap.
Archive all baseline helpers together and use the same harness for both sources.
Use separate processes for cold measurements and deliberately test cache churn,
misses and changed dimensions. Never multiply gains from different workloads.

## Semantic cache dot products, 2026-12-01

On macOS arm64 with CPython 3.13.18, 300 lookups against 128 entries of
256 dimensions evaluated 38,400 dot products. At baseline `f1e8b97`,
cProfile counted 9,868,800 generator calls. The generator and `sum` took
2.31 of 2.48 seconds on the miss profile. Replacing that generator with
`starmap(mul, zip(..., strict=True))` scored 10 (impact 4, confidence 5,
effort 2). The candidate profile placed `sum`, including consumption of
the mapped products, first at 0.32 of 0.41 seconds.

| Workload | p50, ms | p95, ms | p99, ms | Lookups/s | Process peak RSS, MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Hit, baseline | 2.306 | 6.061 | 9.724 | 344 | 34.80 |
| Hit, candidate | 1.316 | 4.615 | 7.398 | 593 | 34.80 |
| Miss, baseline | 2.490 | 7.450 | 13.228 | 284 | 34.78 |
| Miss, candidate | 1.308 | 4.122 | 6.358 | 598 | 35.07 |

Each cell is the median of ten unprofiled process measurements. Run each
source three times to warm up, then alternate which source runs first in
each measured pair. Each invocation uses `scripts/benchmark_foundry.py
--requests 300 --entries 128 --scenario cache-hit` or `cache-miss`.
Use `--app-root` to select the archived baseline. The request loop excludes
startup, HTTP and simulated latency. The hit uses an embedded catalog
prompt. The miss uses a synthetic zero vector to force a full scan.
The candidate finished the loop sooner in 10/10 hit pairs and 9/10 miss
pairs. Host load varied enough that separate Hyperfine batches disagreed
on the hit improvement (701 ms baseline, 1,053 ms candidate for the whole
process). Use the paired results for this comparison.

Both implementations multiply the same floats individually in the same
order and pass the products to the same built-in `sum`. Both keep the
dimension check and strict zip. Cache traversal, first-winner ties and
threshold comparisons use the same scores. This change uses no random
state. The committed golden JSON matched byte for byte. A separate check
against the archived app matched 291 vector pairs, the unequal-dimension
error and cache decisions on both sides of a threshold.
`test_lookup_at_exact_dot_product_threshold` exercises the boundary using
two embedded prompts. On this interpreter, extended-precision
`math.sumprod` moves that pair across its hit threshold.

The earlier feature-hash optimization also reproduced on its original
5,000-embedding workload. Median throughput rose from 6,530 to 12,415
embeddings/s across ten alternating pairs against `4ee7f51`. This comparison
measures embedding generation separately from cache lookup.

## HTTP request path, 2026-12-04

Measured on macOS arm64 with CPython 3.13.18 against a local uvicorn
(`FOUNDRY_LATENCY_MS=0`, `examples/foundry.json`), with one HTTP/1.1
keep-alive connection sending requests one after another. The host was
busy, so each figure is the range of p50 over three alternating runs.

| Request | p50 before, µs | p50 after, µs |
| --- | ---: | ---: |
| Streamed chat completion | 980–1,020 | 270–310 |
| Chat completion, no filter | 165–220 | 165–190 |
| `/foundry/health` | 190–260 | unchanged |

Streamed responses passed a plain iterator to `StreamingResponse`, which
Starlette runs in its thread pool with one hop per SSE event. The events
are already rendered in memory, so `app/wire.py` now replays them from
an async generator. The bytes and the one-write-per-event framing are
unchanged. `test_streaming_stays_on_the_event_loop` fails if a stream goes
back through the thread pool.

A health check costs about as much as an unfiltered chat completion, so
most of each request is spent in uvicorn's HTTP parser, the event loop and
Starlette routing. `httptools` and `uvloop` are therefore runtime
dependencies: uvicorn selects both automatically when they import, and
`tests/test_transport.py` fails if it stops doing so. In the same runs they
brought an unfiltered chat completion from 165–190 µs to 94–111 µs and
health to 76–84 µs. `uvloop` is skipped on Windows, where uvicorn keeps the
asyncio loop. Both are compiled packages, covered by the
[2026-12-07 dependency exposure assessment](dependency-exposure-assessment-2026-12-07.md). With the example
config's default `latency_ms: 400` on `gpt-demo`, the simulated model
latency is over 99% of a chat request; `FOUNDRY_LATENCY_MS=0` removes it.

## Long conversations, 2026-12-10

Measured on macOS arm64 with CPython 3.13 using
`scripts/benchmark_conversation.py --turns 2000`, which sends 2,000
Responses requests that each continue the one before, either through a
conversation or through `previous_response_id`. Requests go to the ASGI app
in process, with `FOUNDRY_LATENCY_MS=0`. The baseline is the app tree at
`ebc3cbf`, run with `--app-root .run/baseline`. The host was busy with
unrelated work, so each cell is the range over three alternating runs.

| 2,000 turns | Before | After |
| --- | ---: | ---: |
| Conversation, total seconds | 6.0–12.6 | 1.6–4.3 |
| Conversation, p50 ms per turn | 1.29–1.85 | 0.49–0.79 |
| Conversation, peak RSS MiB | 556–855 | 114 |
| `previous_response_id`, total seconds | 3.2–8.9 | 2.8–3.8 |
| `previous_response_id`, p50 ms per turn | 1.03–1.36 | 0.44–0.79 |
| `previous_response_id`, peak RSS MiB | 750–855 | 107–113 |

The memory figure is the result to rely on: it was the same to within
7 MiB on every run after the change, and it is what would have ended a
long-running simulator. The timings improved in five of six pairs but vary
too much with host load to quote as a ratio.

An in-process cProfile of 300 turns put `engine.prompt_text_from_messages`
first among the app's own functions (0.25 of 0.43 seconds, 600 calls), then
`ConversationStore.messages` and `ResponseStore.put`, both copying every
message of the history on every turn.

| Opportunity | Impact | Confidence | Effort | Score | Decision |
| --- | ---: | ---: | ---: | ---: | --- |
| Stored responses share their history instead of copying it | 4 | 5 | 2 | 10 | Implemented |
| Flatten the prompt once per request instead of twice | 3 | 5 | 2 | 7.5 | Implemented |
| Keep a running flattened prompt per conversation | 2 | 3 | 4 | 1.5 | Not done |

### Change: stored responses share their history

Each stored response kept its own copy of every message before it, so a
chain of N turns held about N²/2 message copies. `ResponseStore` now keeps
`context` as a tuple of the message objects it was given, and
`ConversationStore.messages` returns the stored messages in a new list.
Nothing writes to a message after it is stored: the generation order, the
filters, the engine and `tools.decide_tool_call` only read them.

- Ordering preserved: yes. The tuple holds the same messages in the same order.
- Tie-breaking unchanged: N/A.
- Floating-point: N/A.
- RNG seeds: N/A. Ids still come from `uuid4` at the same points.
- Outputs: the benchmark digest matched the baseline in all six pairs
  (`46d29bdb732e…` for a conversation, `16d701685a77…` for a chain).
- Tests: `tests/test_response_store.py` checks that a chain shares message
  objects, that a caller's list is not the stored one, and that payloads,
  input items and conversation resources are still handed out as copies.
- Rollback: revert the change to `app/response_store.py` and the
  `list(previous.context)` line in `app/responses.py`.

### Change: the prompt is flattened once per request

`generate` flattened the messages for the filter and the cache, and the
payload builders flattened them again to count tokens. `WireFormat.build`
now receives the text `generate` already has and passes it to the engine.

- Ordering preserved: yes. The same function runs once on the same list.
- Tie-breaking unchanged: N/A.
- Floating-point: N/A. Token counts are integers from the same string.
- RNG seeds: N/A.
- Outputs: the same digests as above, taken after this change.
- Rollback: drop the `prompt_text` argument from `WireFormat.build` and the
  two engine payload functions.

After both changes the profile of the five request paths (plain chat,
filtered and cached chat, a conversation, PII recognition, text analysis)
shows the app's own code at 1–9% of a request, with no function above the
score threshold. What remains in a conversation is one pass over the
history per turn, which the request needs in order to filter, count and
cache the prompt.

To reproduce, archive the baseline with `mkdir -p .run/baseline` and
`git archive ebc3cbf app | tar -x -C .run/baseline`, then run the script
with and without `--app-root .run/baseline` and compare the `digest` fields.
