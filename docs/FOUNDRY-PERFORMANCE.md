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
make oracle-compare
BASE_REF=6498a0b BENCHMARK_ONLY=pii,cache make benchmark-compare
```

The last two set the working tree against a commit. `make oracle-compare`
sends both the same fixed requests, with every clock, id and random
source pinned, and fails if an answer differs.
`make benchmark-compare` times each kind of request in pairs of fresh
processes and flags only what most pairs agree on. Both are described
under [the rounds of 18 December 2026](#three-rounds-of-profile-change-and-review-2026-12-18).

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
are already rendered in memory, so `app/wire.py` replayed them from
an async generator. The bytes and the one-write-per-event framing were
unchanged. `test_streaming_stays_on_the_event_loop` fails if a stream goes
back through the thread pool. Since 2026-12-18 the events are sent by
`wire.RenderedStream` instead (below).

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

## Three rounds of profile, change and review, 2026-12-18

Measured on macOS arm64 with CPython 3.13.18 against the app tree at
`6498a0b`. Requests went to the ASGI app in process with
`FOUNDRY_LATENCY_MS=0`; the container figures are from Docker Engine 29 and
Compose 5.8. The host was busy throughout (load average 10 to 90), so the
method was built for that:

- Times are CPU time of the process, not wall time. Old and new code ran
  alternately, either in one process or as nine fresh-process pairs, and
  each figure is a median or a best-of with the number of pairs the new
  code won.
- The same code compared with itself moved by up to 5% in p50 and 11% in
  CPU on the short workloads, and "won" 5 and 7 of 15 pairs. A difference
  under 10% with fewer than 8 of 9 pairs is reported here as unchanged.
- cProfile inflates call-heavy code 3 to 10 times, so profiles chose where
  to look and the paired runs decided what a change was worth.

Behaviour was held by an oracle that sends 4,361 requests across every
route (streams, filters, cache hits and misses, rate limits, errors, PII
under each index type and policy, management) with `time`, `uuid4`, `random`
and `asyncio.sleep` pinned, and hashes every ASGI message. Its digest for
the base, `6e92b9be…2168a`, is the digest after each change and after all
of them. It does not see chunk boundaries inside one body, concurrency or
`app/cli.py`; each change below says what covers its own blind spot. Every
change also keeps the code it replaces, verbatim, in its tests and compares
with it, and each was then given to a reviewer told to break it. What the
reviewers found is recorded under each change. A last review took all the
changes together: the base's app and this one in separate processes, sent
about 49,000 randomised requests from 90 seeds (PII, `text:analyze`,
filtered and cached chat, streams, rate-limited Responses chains with
item deletion, embeddings) and compared every ASGI message, its boundaries
included. They were byte-identical, and it had no findings. No harness
covers concurrent requests; every state change happens in the handler
before the response object exists, in the base and here.

The oracle, the 54-workload benchmark and the paired comparison were
scratch tools while the changes were made. They are now
`scripts/behaviour_oracle.py`, `scripts/benchmark_requests.py` and
`scripts/benchmark_compare.py`, and `scripts/benchmark_hotspots.py` makes
the per-workload profile tables. `make oracle-compare` and
`make benchmark-compare` run them for a commit (`BASE_REF`, default
`main`) and the working tree. The oracle in `scripts/` differs from the
scratch one in one way: it signs its test tokens with a key made for the
run, where the scratch one held a fixed key, and records each token
without its signature. Its record of the base differs from the scratch
one's in 103 requests, each only in that signature, and its digest for
the base and for all the changes together is `1349615a…4557`.

All changes together against the base, nine alternating fresh-process
pairs of 54 workloads; every pair was won by the new code in each row
shown as changed. This is `BASE_REF=6498a0b make benchmark-compare` on
19 December, with the load average near 5:

| Request, in process | p50 before, ms | p50 after, ms |
| --- | ---: | ---: |
| Streamed chat completion | 0.150 | 0.063 |
| Streamed Response | 0.186 | 0.097 |
| Filtered chat completion | 0.106 | 0.083 |
| Chat answered from the semantic cache, 512 entries | 1.906 | 0.625 |
| Chat that misses the cache, 512 entries | 2.052 | 0.723 |
| Chat answered from the cache, 1 entry | 0.088 | 0.078 |
| PII, 32 characters | 0.050 | 0.040 |
| PII, 5,000 ASCII characters and one email address | 1.519 | 0.233 |
| PII, 50,000 ASCII characters and one email address | 10.181 | 0.705 |
| PII, 5,000 characters of mixed scripts and emoji | 1.841 | 0.416 |
| `text:analyze`, 32 characters | 0.043 | 0.035 |
| `text:analyze`, 8,192 characters | 0.596 | 0.206 |
| `text:analyze`, 8,192 characters, blocklist of 1,000 literal terms | 1.147 | 0.762 |
| Embedding, 1,024 characters | 0.208 | 0.176 |
| Embedding, 8,192 characters | 1.295 | 1.040 |
| Plain chat completion | 0.051 | 0.052 |
| Stored Response | 0.067 | 0.066 |
| `/foundry/health` | 0.011 | 0.011 |

The same comparison on 18 December, with the scratch tools and the load
average between 5 and 17, gave every row within 7% of these except the two
streams, whose "before" was twice as long (0.302 and 0.380 ms). The base's
stream runs in a task group and waits on two more turns of the event loop,
which a busy machine stretches; the new one does not. Quote the gain on
streams as about twice in process (1.9 and 2.4), not the 4 to 5 times of that first
run.

The PII documents hold no digit, which is where the round 3 change gains
most; a document with digits gains less (see that change). Plain chat,
tools, structured output, Responses, conversation items, the management
routes, the request log, authentication failures and rate-limit admission
and refusal did not move. Eight of them came out 1% to 3% slower in the
nine pairs; seven of those, run again as fifteen pairs with both trees as
archives, were between 0.98 and 1.01, and the base against itself gave
0.99 to 1.01. The two digests of
`scripts/benchmark_conversation.py --turns 2000` are those of the base.

### Round 1

The first profile showed no one app function dominating a plain chat
completion. The cost was in particular inputs: long documents, streams,
large caches, and the container start.

| Opportunity | Impact | Confidence | Effort | Score | Decision |
| --- | ---: | ---: | ---: | ---: | --- |
| Send a rendered stream without a task group per response | 4 | 5 | 2 | 10 | Implemented |
| Ship bytecode in the image | 4 | 5 | 2 | 10 | Implemented |
| Probe health every 250 ms while starting | 4 | 4 | 1 | 16 | Implemented |
| PII offsets without a Python step per character | 4 | 5 | 2 | 10 | Implemented |
| Scan sparse cache entries through their non-zero components | 4 | 4 | 3 | 5.3 | Implemented |
| Cosine similarity without a tuple per component | 2 | 5 | 1 | 10 | Implemented |
| Compile each lexicon term once; search a long text once first | 3 | 5 | 2 | 7.5 | Implemented |
| Read the simulation triggers once per filter check | 1 | 5 | 1 | 5 | Implemented |
| Send trigram features straight to the cached hash | 1 | 5 | 1 | 5 | Implemented |
| Count identical features before hashing them | 2 | 2 | 3 | 1.3 | Built, measured, dropped: 2.8 times faster on `"abcd"` repeated, nothing on prose |
| One alternation for the eight jailbreak patterns | 1 | 2 | 1 | 2 | Built, measured, dropped: equivalent on 200,000 texts but slower (599 against 489 µs at 8,400 characters) |
| Prefilter for regex blocklists | 2 | 2 | 4 | 1 | Not done |
| Import `jwt` only when a token arrives | 1 | 3 | 2 | 1.5 | Not done: the bytecode change took most of the start time it would save |
| Reorder routes so common paths match first | 1 | 2 | 3 | 0.7 | Not done: changes which route answers an ambiguous path |

### Round 2

The second profile, taken on the round 1 tree, showed what the first had
hidden behind larger costs.

| Opportunity | Impact | Confidence | Effort | Score | Decision |
| --- | ---: | ---: | ---: | ---: | --- |
| Text elements by `str.translate` instead of a loop over non-ASCII characters | 4 | 4 | 3 | 5.3 | Implemented |
| Hold 8,192 feature hashes so a long text stops evicting its own | 3 | 5 | 1 | 15 | Implemented; costs memory |
| Count a context's characters once for the rate-limit estimate | 3 | 4 | 3 | 4 | Implemented |
| Faster request-log read for the console | 2 | 3 | 4 | 1.5 | Not done: 1.4 ms per 1,000 rows, on a poll, in a mutation-gated module |
| Cheaper request ids than `uuid4` | 1 | 2 | 2 | 1 | Not done: changes the ids |

### Round 3

On the tree with both rounds, a plain chat completion takes 52 µs in
process (p50), a filtered one 84, a streamed one 63 and a stored Response
70, and the largest app function in any of them is 5% of the profile. Two
workloads still had one function at half the request: `pii.detect` (six
regex scans of the whole document) and `embed_text`.

| Opportunity | Impact | Confidence | Effort | Score | Decision |
| --- | ---: | ---: | ---: | ---: | --- |
| Skip a PII pattern for a text that cannot hold a match | 3 | 5 | 2 | 7.5 | Implemented |
| Scan only the PII categories a request asks for | 2 | 5 | 1 | 10 | Implemented |
| Faster `embed_text` beyond the hash cache | 2 | 2 | 4 | 1 | Not done: what is left is BLAKE2b per new feature and one dict update per feature |
| `run_responses` reads the whole history once per chained turn | 2 | 3 | 4 | 1.5 | Not done: the filter and the cache need the text; see 2026-12-10 |
| One combined pattern for the six PII detectors | 2 | 1 | 4 | 0.5 | Not done: overlapping matches of different detectors would be lost |

Nothing else scores 2 or more. The fixed cost of a request is now uvicorn,
Starlette and JSON, as it was on 2026-12-04.

### Change: a rendered stream is sent without a task per response

uvicorn advertises ASGI 2.3, and below 2.4 Starlette's `StreamingResponse`
runs every stream in a task group beside a task that waits for the client
to go. A simulator stream is fully rendered before the response exists, so
that bought nothing. `wire.RenderedStream` sends the same start message,
one body message per SSE event and the empty terminator, and never reads
`receive`. `wire.replay` is gone.

- Ordering preserved: yes. The same events in the same order, one write each.
- Tie-breaking unchanged: N/A.
- Floating-point: N/A.
- RNG seeds: N/A.
- Outputs: oracle digest unchanged. `tests/test_rendered_stream.py` keeps
  the old path and compares every ASGI message for chat and Responses
  streams (usage, tool calls, filtered, blocked, reasoning, a cache hit
  replayed, faults), and the raw bytes with chunked framing over a real
  uvicorn.
- Disconnects: the log record, rate-limit settlement, cache store and
  stored Response all happen before the response object exists, in both
  designs. A reader that stalls on a 2 MB stream and resets left the same
  state in both.
- Known difference: with `--timeout-graceful-shutdown` and a peer that has
  stalled mid-stream, shutdown now logs a `CancelledError` traceback for
  that connection. No request state differs.
- Review: one stale docstring, fixed.
- Rollback: restore `wire.replay` and the two `StreamingResponse` calls.

Streamed chat 373 → 64 µs CPU in process (9 of 9 pairs) on the busy
machine of 18 December, and 150 → 63 µs p50 the next day at a load average
near 5. The in-process driver's asyncio loop and a busy machine both
inflate the old figure; over a real uvicorn with uvloop it was 0.56–0.58 →
0.38–0.39 ms of server CPU per request.

### Change: the image ships bytecode, and health is probed every 250 ms while starting

The image had no bytecode and a read-only filesystem, so every start
compiled about 330 modules and discarded them. The runtime stage now
compiles `app/` and the virtual environment, and from the standard library
exactly the modules the server loads: `scripts/compile_stdlib_in_use.py`
starts the server at build time, fetches `/foundry/health` and compiles
what the process then holds (157 modules). All of it is hash-checked, so a
file or a whole `app/` mounted over the image's runs the mounted code.
`.dockerignore` became an allowlist.

The `HEALTHCHECK` probes every 250 ms during a 30 s start period and every
10 s after the first success. `compose.yml` and
`examples/journey/compose.yml` no longer carry a healthcheck of their own,
so the image's applies.

- Behaviour: the running server is the same code; the oracle does not
  cover the image. An image built from the tree with every change here
  answered 458 of 458 recorded live requests alike
  (`scripts/replay_container.sh`) and `scripts/scan_image.sh` found
  nothing. `python -v` in the image built for this change alone showed 328
  modules loaded from bytecode and none from source.
- Known difference: a server that hangs without exiting is reported
  unhealthy after about 130 s instead of 105 s.
- Review: one finding, fixed. `start_interval` written in a compose file
  makes Compose 2.24 to 5.0 refuse to create the container on an engine
  older than 25, and fails validation before Compose 2.21. With the key
  only in the image an older engine ignores it and probes every 10 s. That
  is from Compose's source and the engine's documentation; no old engine
  was run.
- Rollback: revert `Dockerfile`, `.dockerignore`, the two compose files
  and the script.

| Container start | Before | After |
| --- | ---: | ---: |
| Process start to first 200, min / median ms (n=15) | 560 / 970 | 133 / 218 |
| `docker compose up -d --wait`, min / median s | 5.35 / 5.42 | 0.91 / 1.14 |
| Image size, MB | 167.6 | 180.5 |

### Change: PII offsets come from encoded bytes, not a loop over characters

`_positions` summed UTF-16 units with a generator step per character, and
`text_elements` looped over every character outside ASCII. UTF-16
positions are now read from the plane byte of the UTF-32 encoding (0 is
one unit, anything else two). Text elements come from `str.translate` to
one letter per character kind, four `str.replace` calls for the joining
rules (`rr`→`rR` pairs regional indicators left to right without overlap,
then `zr`, `zs`, `cn`), and `itertools.accumulate`.

- Ordering preserved: yes. Offsets are position order.
- Tie-breaking unchanged: N/A.
- Floating-point: N/A.
- RNG seeds: N/A.
- Outputs: oracle digest unchanged. The old functions are kept verbatim in
  `tests/test_language_pii.py` and compared over every code point, the
  joining edges, and the route under every index type and policy kind.
- Memory: the character kinds are remembered for at most 8,192 code points
  (0.55 MB), then forgotten together.
- Review: about 24 million differential cases, no difference. A text of
  25,600 characters the memo has never seen is 1.24 times slower than
  before, once.
- Rollback: restore the two functions from the tests' references.

`text_elements` on 5,000 characters: CJK 847 → 166 µs, emoji 966 → 194,
ASCII 78 → 62.

### Change: a PII pattern is not run where it cannot match

Five of the six detector patterns have a digit on every path through them
and Email's has an `@`. Each detector carries that as a quick test and is
skipped when the text fails it; a detector whose category the request
excluded is skipped too.

- Ordering preserved: yes. A skipped pattern has no match, and excluded
  entities were dropped before overlaps were settled.
- Tie-breaking unchanged: yes, for the same reason.
- Floating-point: N/A.
- RNG seeds: N/A.
- Outputs: oracle digest unchanged. A test reads each compiled pattern's
  structure and fails if a pattern can match without the character its
  detector names; another compares the digit test with `\d` for every code
  point, so Arabic-Indic and full-width digits count as the patterns count
  them. `detect` as it was is kept and compared.
- Review: 300,000 differential cases against the base's `detect`, no
  difference; the reading of the patterns was found to err only towards
  scanning.
- Rollback: remove `needs` and the two `continue` lines.

`detect` on 5,000 characters of prose: no digit or `@` 356 → 3 µs; digits
but no `@` 389 → 314; `Email` only requested 380 → 68. A text with both is
scanned as before and pays 1.5 µs for the tests (25 µs if not ASCII).

### Change: sparse cache entries are scanned through their non-zero components

An entry stored with at most 60% non-zero components keeps an
`itemgetter` of those indices and a tuple of their values, and a lookup
with a query of finite floats sums only those products. `cosine_similarity`
sums `map(mul, first, second)` instead of building a tuple per pair.

- Ordering preserved: yes. Entries are visited in the same order.
- Tie-breaking unchanged: yes. First entry within the threshold wins.
- Floating-point: identical bits. CPython 3.13's `sum` keeps a running
  float and a Neumaier compensation; a product with a zero component is a
  signed zero, which changes neither. A query holding an infinity or NaN
  would make an omitted product NaN, so such queries take the full scan.
- RNG seeds: N/A.
- Outputs: oracle digest unchanged. `tests/test_semantic_cache.py` keeps
  the old lookup and compares results, events and counters with every
  float as its bytes over random store, lookup, flush and expiry
  sequences.
- Known difference: a caller that changed a vector's list after storing it
  was followed by the old scan and is not by this one. Nothing in `app/`
  does; the docstring now says a stored vector must be left alone.
- Memory: about 620 bytes per entry for a short prompt at 256 dimensions.
- Review: 1.27 million differential cases, no difference; the aliasing
  note above and one test gap, both fixed.
- Rollback: drop `CacheEntry.support` and the branch in `_lookup_locked`.

A hit at 512 entries 2,249 → 375 µs for the scan, 2.8 → 1.0 ms for the
chat request. Storing an entry costs 9 µs more.

### Change: lexicon terms are compiled once, and a long text is searched once first

`_lexicon_severity` rebuilt and looked up each term's pattern on every
call. Each term's pattern is now compiled once. For a text of 128
characters or more, one alternation of the category's terms is searched
first: no match means no term matches, and a match gives the position
every term search can start from. A prompt-side filter check reads the
`[simulate:…]` triggers once, not twice.

- Ordering preserved: yes. The band loop and the matched list are unchanged.
- Tie-breaking unchanged: yes. An alternation reports the leftmost start
  of any alternative, so no term matches before it, and
  `Pattern.search(text, start)` still sees the character before `start`.
- Floating-point: N/A.
- RNG seeds: N/A.
- Outputs: oracle digest unchanged. `tests/test_lexicon_severity.py` and
  `tests/test_filter_policy_triggers.py` keep the old functions and
  compare.
- Review: 287,692 differential cases, no difference. The first version was
  up to 1.6 times slower when the only match came late in a long text;
  searching from the first match fixed it (worst case now 1.00 to 1.04).
- Rollback: restore `_lexicon_severity` from the test's reference.

`analyze_text` on 8,192 clean characters 615 → 337 µs; on 32 characters
11.8 → 5.1 µs.

### Change: the feature-hash cache holds 8,192 entries

A text over about 1,500 characters has more distinct trigrams than the
1,024 the cache held, so it evicted on nearly every lookup. English prose
has about 6,500 distinct trigrams. Trigram features also now go straight
to the cached hash, skipping a length check they cannot fail.

- Ordering preserved: yes. The same features in the same order.
- Tie-breaking unchanged: N/A.
- Floating-point: identical. The cache returns what a fresh hash would.
- RNG seeds: N/A.
- Outputs: oracle digest unchanged; `tests/test_embeddings_api.py` compares
  bytes with the old `embed_text`.
- Memory: this is the one change that trades memory for time. Full of
  trigrams the cache holds 2.0 to 2.8 MB where it held 0.2 MB, and at most
  3.5 MB.
- Review: one stale line in this document, fixed.
- Rollback: set `_HASH_CACHE_SIZE` to 1024.

An embedding of 2,000 characters whose features have been seen 619 → 316
µs; 8,192 characters 2,776 → 1,333 µs. Under 1,500 characters, and for
text that never repeats, unchanged.

### Change: a context's characters are counted once for the rate-limit estimate

A Responses request to a deployment with a token limit is charged for the
turns it continues from, and found them by walking every earlier message
on every request. `Context.characters()` keeps a running total per
segment, counted the first time it is asked for, so a turn counts only
itself. A deployment with no limit never counts, and its write path is the
code it was.

- Ordering preserved: yes. The count is a sum of integers.
- Tie-breaking unchanged: N/A.
- Floating-point: N/A.
- RNG seeds: N/A.
- Outputs: oracle digest unchanged. `tests/test_rate_limits.py` checks the
  charge of each of 60 turns of a chain and of a conversation against the
  old walk; `tests/test_response_store.py` compares over 2,000 random
  branching extends and a conversation with deletions.
- Assumption: a stored message never changes, which `size` already relies
  on. The reviewer traced every write to a message in `app/` and found
  none after storing.
- Mutation gate: `app.response_store` 291 killed, 0 survived (260 before).
- Review: no findings.
- Rollback: restore `wire._characters` and its call.

The estimate for a 200-turn chain 175 → 0.6 µs; the whole limited request
252 → 86 µs. A chain first counted after it was built pays one walk of
about 1.5 times the old cost, once.
