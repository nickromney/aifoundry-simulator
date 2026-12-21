# Implicit invariant audit, 20 December 2026

Audited `55b1f80` on main: every module in `app/`. Not covered: the Terraform
provider, the console's JavaScript and `scripts/`. An implicit invariant here
is a property the code depends on, or a docstring asserts, that nothing
enforces in one place. Each was either argued to hold or broken by an input
that was run. The findings refer to that revision even after fixes land; the
Status column says what has changed since.

The probes are in [invariants-2026-12-20/](invariants-2026-12-20/README.md),
kept as they were run.

[Broken, by a data-plane key](#broken-by-a-request-with-a-data-plane-key)
· [Broken, by admin or operator](#broken-by-an-admin-key-or-operator-setting)
· [Routing, auth and CLI](#routing-auth-and-cli)
· [Unreachable](#broken-only-when-a-class-is-called-directly)
· [Holds](#holds)

## How to read a verdict

- **Proved (SMT)**: Z3 found the negation unsatisfiable, over real numbers.
  Float rounding is outside the model.
- **Proved**: an argument by induction, case analysis or exhaustion over the
  whole domain, given beside it.
- **Tested**: random or sampled cases found nothing. Not a proof.
- **Counterexample**: an input that was run, with what it returned.

## Broken by a request with a data-plane key

| # | Invariant | Counterexample | Result | Status |
| --- | --- | --- | --- | --- |
| 1 | A `characterMask` redaction of JSON is still JSON (`docs/PII.md`) | text `{"content":"hello\njane@contoso.com"}` | the `n` of `\n` is masked | Fixed, PR 50 |
| 2 | A parsed body can be written back as JSON (`app/json_body.py`) | raw bytes `ED A0 80`, or a UTF-16 body with `\ud800` | 500 | Fixed, PR 50 |
| 3 | Every schema walk is depth-bounded | project Responses, strict schema nested 1,500 deep | 500, where the account answers 400 | Fixed, PR 50 |
| 4 | A bad regex item is refused | blocklist item `a{99999999999}` | 500 on both blocklist routes | Fixed, PR 50 |
| 5 | The output filter only blocks a message (`app/responses.py`) | output-only regex matching the empty string, with a forced tool call | 500 on Responses | Fixed, PR 50 |
| 6 | A structured answer is bounded by the depth cap (`app/tools.py`) | strict schema, arrays with `minItems: 8` nested 6 deep, 367 bytes | 2.8 MB reply; each level multiplies by 8 | Fixed, not yet committed: an answer stops at 10,000 values |
| 7 | Tool-call `arguments` is JSON | `[simulate:tool_call=f:{"a":NaN}]` | `arguments` is `{"a":NaN}` | Fixed, not yet committed |
| 8 | The tool trigger takes its own JSON | two triggers in one message, or a later `}]` | the greedy match widens and the arguments are silently rebuilt from the schema | Fixed, not yet committed |
| 9 | The tool trigger regex is linear | `[simulate:tool_call=a:{` repeated 16,000 times | 1.5 s; four times per doubling | Fixed, not yet committed |
| 10 | Blocklist regexes are searched in bounded time | item `(a+)+$`, then text `aaaa…!` | time doubles per character | Open |
| 11 | The 5,120 text-element limit bounds the work per document (`app/pii.py`) | one base character with 80,000 combining marks, 200 triggers | 21 s, 15 MB reply | Open |
| 12 | `completion_tokens` is at most `max_tokens` | `max_tokens: 1`, a forced call to a long-named tool | `completion_tokens: 9` | Fixed, not yet committed |
| 13 | Following `last_id` ends | a conversation with four items sharing one ID, `limit=2` | `has_more` forever | Fixed, not yet committed: a repeated ID is given a new one |
| 14 | Deleting one item ID removes one item | the same conversation | all four go | Fixed, not yet committed: as row 13 |
| 15 | An identical prompt is a cache hit | `score_threshold: 0.0`, the same prompt twice | 1 of 5 missed; the score header also reads `-0.000000` | Fixed, not yet committed |
| 16 | A strict schema that is accepted gets an answer that fits it | a `$ref` to a `$ref`, an escaped pointer, a pointer into a list, a `required` name with no property, nine nested objects | `null` or a missing property | Part fixed: `$ref` chains, escapes and list indexes. Open: a `required` name with no property (a test pins the answer) and nine nested objects (the depth cap is 8) |
| 17 | A wire entity has a length of at least 1 | `"e\u0301 x [simulate:pii=Person:\u0301]"` with text elements | length 0 | Open |
| 18 | Masking is a fixed point | `a@b.coa@b.coa@b.co.a@b.co` | a second pass finds `.a@b.co` | Open |
| 19 | A blocklist cannot vanish between the check and the write | `removeBlocklistItems` with the blocklist deleted while the body is read | 500; `addOrUpdate` answers 404 | Fixed, not yet committed |
| 20 | A literal blocklist item matches text that contains it | item `ΑΣ`, text `ΑΣΑ` | no match: `lower()` writes a final sigma for one and not the other | Fixed, not yet committed |
| 21 | Tools are identified by name | two tools named `f` | `required` calls the first, a named choice the last | Fixed, not yet committed |
| 22 | Every request that reaches a runner leaves a record (`app/request_log.py`) | any 500 above | `recorded` is unchanged | Fixed, not yet committed |

Rows 1 to 5 were fixed first because each was a 500 or a broken body from an
ordinary request. Rows 6 and 9 to 11 are denial of service by a key holder.

## Broken by an admin key or operator setting

| # | Invariant | Counterexample | Result | Status |
| --- | --- | --- | --- | --- |
| 23 | Any limit the config accepts can be admitted against | `requests_per_minute` or `latency_ms` of 10^400 | PUT 201, then every request to the deployment is 500 | Fixed, not yet committed: limits up to 10^12, `latency_ms` up to 600,000 |
| 24 | A config refusal is a `ConfigError` | `semantic_cache.score_threshold` of 10^400 | `OverflowError`: 500 on the PUT, a traceback at start | Fixed, not yet committed |
| 25 | An integer field is not a boolean | `latency_ms: true`, `ttl_seconds: true`, `max_entries: true` | accepted and read back as `true`; the rate-limit fields refuse it | Fixed, not yet committed |
| 26 | Owed requests never exceed the limit by more than one | 10 requests at 60 a minute, then PUT 6 a minute | 10 owed against 6 | Intended: `docs/RATE-LIMITS.md` says a lowered limit applies to what is already owed |
| 27 | Every fault rule names a loaded deployment | delete a deployment a rule names | 204; PUT of the same rule set is then 422 | Fixed, not yet committed: the delete is a 409 |
| 28 | An override that passes `isdigit()` is a number | `FOUNDRY_LATENCY_MS=²` | every request is 500; `app/query.py` guards against this | Fixed, not yet committed |
| 29 | Waiting `Retry-After` is enough | 6 a minute: six at t=0, one at t=1, refused at t=1 with 9 | refused again at exactly t=10 | Left: only an exact fake clock sees it, and either fix changes a recorded header or the burst size |
| 30 | `embed_text` maps only empty input to the fixed vector | `?`, `!!`, `你好` | all equal the empty text's vector | Left: a reference test pins the vectors, and the cache's `user: ` prefix hides it |

Row 29 needs a clock that lands exactly on the second, so only a test's fake
clock sees it. Row 30 is softened in the cache by the `user: ` prefix on
every prompt.

## Routing, auth and CLI

No credential bypass was found: `alg: none`, HMAC with the public key and
crossing a data key with an admin key all fail, and 2,400 probes without a
credential got only 401, 404 or the redirect in row 31.

| # | Invariant | Counterexample | Result | Status |
| --- | --- | --- | --- | --- |
| 31 | A project request stays on the project | `GET /api/projects/p/openai/v1/models/` | 307 to `/openai/v1/models`, before authentication | Fixed, not yet committed |
| 32 | A route matches only its path | `GET /openai/v1/models%0A` | 200; the newline reaches path parameters | Fixed, not yet committed |
| 33 | A version that is not a date is unserved (`app/errors.py`) | `api-version=2024-1٠-21` | 200 | Fixed, not yet committed |
| 34 | Reset returns to what the config file describes | overwrite a `public_key_file`, then reset | the old key is still trusted until a restart | Fixed, not yet committed |
| 35 | A bad JWKS document is a 401 | a private JWK under the token's `kid`, or `[` repeated 300,000 times | 500 | Fixed, not yet committed |
| 36 | A configured URL is the only host contacted (`app/http_client.py`) | `http_proxy` set | the request goes to the proxy | Intended: the docstring now says a proxy the environment names is used |
| 37 | `http_client.send` raises only `TransportError` | `http://[::1` | `ValueError` | Fixed, not yet committed |
| 38 | The timeout bounds a request | a server sending 6 bytes at 0.7 s intervals, timeout 1.0 | returned after 4.2 s | Open |
| 39 | The CLI exits 1 with a message | `faults-set` on a missing file; `embed` on a 200 that is not JSON | traceback | Fixed, not yet committed |
| 40 | Every configured key can be presented | `api_keys: ["ключ-€"]` | 401: headers are latin-1 | Open |

## Broken only when a class is called directly

- **A refund never lowers a window that did not charge it.**
  `RateLimiter.settle` after the window turned over between admit and settle
  erases another request's charge. Over HTTP a cache hit never yields to the
  event loop between the two calls, so the window cannot turn over.
- **`lookups == hits + misses`.** A stored vector of another dimension makes
  the lookup raise after it is counted. Every deployment write flushes the
  cache, so stored vectors always match.

## Holds

### Proved (SMT)

`core/z3proof.py`, the request side of `RateLimiter.admit` over the reals,
for any timing, limit and interval:

- owed requests stay in [0, limit + 1);
- `x-ratelimit-remaining-requests` stays in [-1, limit];
- tokens used stay in [0, tokens per minute].

Not modelled: float rounding, and a limit changed while requests are owed
(row 26). An exhaustive run of the real class over 14 configurations and
18^5 schedules each found no violation either (`core/stateful.py`).

### Proved

- **The sparse cache scan equals the full scan bit for bit.** Every skipped
  product is a signed zero. Adding one changes neither the running sum, which
  is never -0.0, nor the compensation term of the built-in `sum`. 3,000
  adversarial vectors agree.
- **`PromptSize.stripped` is the stripped length of the flattened prompt.**
  Every chunk holds a `:` that is not whitespace, so stripping reaches only
  into the first chunk's start and the last chunk's end.
- **`prompt_characters` and `Context.characters()` are additive.** A list
  counts the sum of its items, so a chain counts as its segments added up.
- **No stop sequence is inside a text answer.** The cut is at the earliest
  match, and any occurrence would start before it.
- **A text answer's `completion_tokens` is at most `max_tokens`.** The text
  is cut to four characters a token after reasoning is spent. Row 12 is the
  tool-call exception.
- **Fault rules.** `fired` is at most `times`, a request suffers at most one
  fault, and one seed and request order give the same decisions: all under
  one lock, with one seeded generator read only inside it.
- **The request log.** The sequence only rises, held is at most capacity,
  and the summary totals the held records.
- **A conversation's context is the messages of its entries**, by induction
  over append and delete.
- **With unique IDs, following `last_id` visits every item once, in order.**
- **A stale cache ticket is never stored**: the epoch is compared under the
  lock that a flush takes.
- **`parse_limit` never raises**: the digits are length-checked before
  `int` reads them.
- **PII**: entities are sorted, do not overlap and slice the text to their
  own text; UTF-16 offsets are exact for every code point; a mask keeps the
  length. By induction and by exhaustion over all 0x110000 code points.
- **Every refusal renders on every endpoint and operation**: 11,728
  combinations, each a 4xx JSON object.
- **Reset replaces every store in `AppState`** but the two its docstring
  names.
- **`alg: none` and HMAC with the public key are impossible**: the header's
  algorithm is checked against one name before a key is chosen.
- **A keyless config accepts only tokens**, by the three places `authorize`
  returns.

### Tested

- No 500 from wrong JSON types: 281,752 requests on 32 routes, and 6,000 on
  the Language and Content Safety routes. The 500s in the tables lie outside
  those generators.
- A GET body is a PUT body that changes nothing, for the 7 resources of the
  test config.
- No route shadows another, for 62 routes and 20 parameter values each.
- Key comparison never raises on any header bytes: 3,000 cases. It is not
  constant-time, and nothing says it is.
