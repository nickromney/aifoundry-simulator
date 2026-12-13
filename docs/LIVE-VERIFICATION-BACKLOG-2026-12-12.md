# Live verification backlog, 12 December 2026

The fixes for the [12 December review](FOUNDRY-REVIEW-2026-12-12.md) were made
with no access to a live Foundry resource. Each choice below follows recorded
evidence where it exists, and Microsoft's documentation or the OpenAI SDK
where it does not. This page batches what a single approved capture session
should record to confirm or correct them. Follow [LIVE-CAPTURE.md](LIVE-CAPTURE.md)
for method, consent and sanitisation. Record with `scripts/live_fixture.py
--stable-ids --framing` so ID linkage and raw stream framing survive.

Each row says what the simulator does now, so a capture can be compared
directly. "Test" names where the local behaviour is pinned.

## 1. Rate limits after a quota change (C1)

Deployment at 3 RPM. Send three requests, lower to 1 RPM through ARM, then send
requests at 0 s, 179 s and 180 s.

| Question | Simulator now | Test |
| --- | --- | --- |
| `x-ratelimit-remaining-requests` on a refusal when more is owed than the new limit | Unclamped: limit − owed − 1, e.g. −3 (ordinary exhaustion still −1) | `tests/test_rate_limits.py` |
| Is existing debt kept and given back at the new, slower rate? | Kept; first admission after 180 s | same |
| `x-ratelimit-reset-requests` on that refusal | 240 | same |
| Does the change apply at once to requests already in flight? | Yes for admission; an in-flight success can still report a negative remainder | — |
| Next admission after ordinary RPM exhaustion (console wording) | One request is given back per `window / limit` seconds | `tests/test_console.py` |

## 2. Policy edits and the semantic cache (C2)

Attach a blocklist to output on a deployment, prime a completion, then add an
item matching the completion and resend at 0 s, 30 s, 2 min and 5 min.

| Question | Simulator now |
| --- | --- |
| How long until a blocklist or content filter edit applies to inference? | Next request (Microsoft says blocklist changes can take minutes) |
| Can a response filtered under the old rules be served after the edit? | No: every effective policy write flushes the cache |

## 3. Structured output and schema validation (C4, F6)

Send each to chat `response_format`, Responses `text.format`, a chat function
tool and a Responses function tool, on the account and the project endpoint.

| Question | Simulator now |
| --- | --- |
| Status, code, param and message for a strict schema missing `additionalProperties: false` | 400 `invalid_json_schema` / `invalid_function_parameters`, message `Invalid schema for <subject>: In context=(...), ...` |
| Same for a property not in `required`, root `anyOf`, non-object root | as above, naming the rule |
| **Priority.** Are `pattern`, `format`, `minimum`, `minItems` refused under strict? | Refused (Microsoft's table); current OpenAI accepts some of these. Pydantic models with `datetime`, `UUID` or `Field(ge=...)` sent through the SDK's `.parse()` hit this, so if live accepts them, drop them from `app/tools.py:STRICT_UNSUPPORTED` |
| How are the 5-level and 100-property limits counted (arrays, `$defs`)? | Arrays add no level, each `$defs` entry starts at 1, definitions count toward 100 |
| Is a malformed nested shape (e.g. `required: [{}]`) refused when not strict? | 400 in every mode |
| A local `$ref` that resolves to nothing, or loops, when not strict | 400 |
| Non-boolean `strict` | 400 |
| Strict tool with `parallel_tool_calls: true` | Accepted |
| Does Responses default a tool's `strict` to true? | No: absent means legacy (matches recorded `strict: false`) |

### Completion budgets (F6 part 2, not implemented)

Needed before the simulator can signal incomplete structured output:

- Strict `json_schema` with `max_completion_tokens` / `max_output_tokens` of 1, 16
  and just under the full answer, on a plain and a reasoning model. Record
  `finish_reason`, or `status` with `incomplete_details.reason`, the partial
  content and `usage` including `reasoning_tokens`.
- The same budgets with a forced strict function call, non-streamed and
  streamed. Record the raw SSE to the terminal event: whether argument deltas
  stop mid-JSON, whether `response.function_call_arguments.done` or
  `response.output_item.done` arrives, and final item and response status.
- A GET of a stored response that the budget cut off.
- Whether reported completion tokens ever exceed the cap, and how a request is
  charged when reasoning uses the whole budget.

## 4. Responses state and paging (F4, F5)

Create a response with 45 input items.

| Question | Simulator now | Test |
| --- | --- | --- |
| Default order of `GET /responses/{id}/input_items` | `desc` (OpenAI SDK docstring) | `tests/test_paging.py` |
| Default page size | 20 | same |
| Is `before` accepted? | Yes | same |
| `before` and `after` together | The page between them, filled from the `after` side; empty if reversed | same |
| Unknown cursor, malformed `limit` | 400, `param` names the cursor or `limit` | same |
| Project endpoint: empty or wrong-typed `input`, unsupported parameter, chat or embeddings under the project prefix, conversation errors | Account endpoint's errors; only missing input, unknown previous ID and unknown deployment are mapped | `tests/test_live_replies.py` |
| Account endpoint wording for missing `input` and unknown `previous_response_id` | Simulator's own | — |
| Project stream `tool_choice` when tools are declared but not required | `"auto"` (project streams without tools recorded `null`) | named exclusion |
| Effort `max` on a non-trivial prompt with a small output budget | Reasoning spends the budget, response incomplete | partial compare |

## 5. Embeddings (F3)

| Question | Simulator now | Test |
| --- | --- | --- |
| Error for `input: ""` and `["a", ""]` | 400, code null, `param` `input` / `input[1]`, OpenAI-style message | `tests/test_embeddings_api.py` |
| Error for 2,049 inputs | 400, `param` `input`, message names 2048 | same |
| Same refusals on `/openai/deployments/{d}/embeddings` | Refused there too | same |
| Model Inference `/models/embeddings` | Unchanged, accepts both | same |
| Per-input token limits | Not modelled | — |
| Model Inference with a non-string `model` | 422 `invalid_parameter` | `tests/test_wire_types.py` |
| Embeddings 429 shape | Not recorded | — |

## 6. Language PII (F7)

Send "😀 a@example.com", a combining sequence ("é"), a ZWJ emoji and a
flag before an email, once per `stringIndexType`.

| Question | Simulator now |
| --- | --- |
| `TextElement_v8` offsets for combining marks, ZWJ and flags | Counted as code points: a known difference |
| `Utf16CodeUnit` and `UnicodeCodePoint` accepted on `/language/:analyze-text` | Yes |
| Invalid `stringIndexType` | 400 `InvalidParameterValue` |
| Unknown name in `excludePiiCategories` | 400 (Azure may ignore it) |

## 7. Identity, headers and versions (F1, F2)

| Question | Simulator now |
| --- | --- |
| `x-ms-error-code` on a role refusal | Not sent (matches both no-role captures) |
| `x-ms-error-code` on an invalid or expired token | Sent: confirm |
| `system_fingerprint` on chat | `fp_aifoundry_simulator` for the APIM pairing contract; live sent null (strict xfail) |
| Unsupported `api-version` on deployment chat and Content Safety | Presence checked only, so 200 |
| `x-ms-served-model` and model rules on models other than the recorded one | Follow `app/model_rules.py` |
| `usage` against the simulator's estimate (floor(chars / 4) + 8 on chat) over multiple turns | Estimated |
