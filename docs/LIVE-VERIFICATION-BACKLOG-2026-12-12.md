# Live verification backlog, 12 December 2026

The fixes for the [12 December review](FOUNDRY-REVIEW-2026-12-12.md) were made
with no access to a live Foundry resource. Sections 3 to 7 were recorded on 15
December. Sections 1 and 2 are still to do: they change a live deployment. Each choice below follows recorded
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

**Recorded on 15 December 2026** from `gpt-6.1-terra`, with 102 requests from
`scripts/live_schema_probes.py`. The replies are in
`tests/fixtures/live_schema.json`, `tests/test_live_schema_replies.py` holds the
simulator to them, and the simulator was corrected where it differed.

| Question | Live | Simulator before |
| --- | --- | --- |
| **Priority.** Are `pattern`, `format`, `minimum`, `minItems` refused under strict? | No: accepted on all four surfaces, on the account and the project | Refused |
| Other keywords in Microsoft's unsupported table | `minLength`, `maxLength`, `maximum`, `multipleOf`, `maxItems`, `patternProperties` accepted; the rest refused as `'allOf' is not permitted.` | All refused |
| An unknown `format` | 400 `'no-such-format' is not a valid format.` | Refused as a keyword |
| Missing `additionalProperties: false`, or a property not in `required` | 400, in the simulator's wording | Same, but see the code below |
| Error code on chat `response_format` | `null`; on Responses `invalid_json_schema` | `invalid_json_schema` on both |
| Root `anyOf` or a non-object root | 400 `schema must be a JSON Schema of 'type: "object"', got 'type: "None"'.` | Own wording |
| Level limit | 6 accepted, 11 refused: `11 levels of nesting exceeds limit of 10.` Arrays add no level | 5 |
| Property limit | 101 accepted, in one object or split with `$defs` | 100 |
| `required: [{}]` when not strict | 400 `{} is not of type 'string'.` | Own wording |
| A `$ref` that resolves to nothing, or loops, when not strict | Accepted | 400 |
| Non-boolean `strict` | 400 `invalid_type` | 400, code `null` |
| Strict tool with `parallel_tool_calls: true` | Accepted | Same |
| Does Responses default a tool's `strict` to true? | On the account, yes: it closes the schema, requires every property and reports `true`. On the project, no (recorded 11 December) | No |
| Strict `text.format` missing `additionalProperties: false` on the project | Accepted: the project closes it. A tool is still refused | 400 |
| Budget of 16 on a strict format or forced strict call | Cut mid-JSON. Chat `length`; Responses `incomplete`, and the item too | Answered in full |
| Reasoning that uses the whole budget | Chat: empty content, 64 of 64 tokens. Responses: only a reasoning item, 62 of 64 | Same shape |
| Budget of 1 | Responses: 400 `integer_below_min_value`, minimum 16. Chat: 400 `Could not finish the message because max_tokens...` | Answered |

No reply reported more completion tokens than its cap.

A second set of probes the same day settled most of what that left:

| Question | Live |
| --- | --- |
| Smallest chat budget | Refused at 1 for text, 2 and 4 for a format, 2 to 8 for a call. Answered at 8 and 12 for a format, 12 for a call |
| A `$defs` entry's levels | 10 levels accepted, inline or in `$defs` |
| A tool that leaves `strict` out and cannot be made strict | Answered |
| `not` beside a `type` | 400 `Unsupported keywords ('not',).` |
| A cut stream, and a GET of a cut response | Recorded; both `incomplete` |

Still open: the property limit, and chat budgets of 2 to 15 for text, 5 to 7 for
a format and 9 to 11 for a call.

## 4. Responses state and paging (F4, F5)

**Recorded on 15 December 2026.** The replies for sections 4 to 7 are in
`tests/fixtures/live_surfaces.json`, and `tests/test_live_surface_replies.py`
holds the simulator to them.

| Question | Live | Simulator before |
| --- | --- | --- |
| Default order and page size of `input_items` | `desc`, 20 | Same |
| `before` | Ignored, an unknown one included | Honoured |
| Unknown `after` | 404 `No item found with id '…'` | 400 |
| `limit` | 0 gives an empty page with `has_more: true`; 101 and text are 400 | 0 refused |
| Empty `input`, or `[]` | 400 `One of "input" or "previous_response_id" or 'prompt' or 'conversation' must be provided.` | Own wording |
| Unknown response or conversation | `Response with id '…' not found.`; 404, but 400 for a conversation through a project | Own wording |
| Unknown field | 400 `unknown_parameter` | `parameter_not_supported` |
| Errors through a project | Mostly the account's with a `request_id`; `invalid_payload` for effort `max`, a wrong-typed `input` and a malformed previous id | Three mapped |
| Project stream `tool_choice` with tools declared | `null` | `"auto"` |
| Embeddings through a project | 404: no such route | Answered |
| Effort `max` with a small budget | Spends it; `incomplete` | Same |

Not recorded: errors on listing a conversation's items, and a negative `limit`.

## 5. Embeddings (F3)

**Recorded on 15 December 2026.**

| Question | Live | Simulator before |
| --- | --- | --- |
| `input: ""` | 200 with a vector, 0 tokens, on v1 and deployment routes. `/models` answers 400 | 400 |
| `[]` and `["a", ""]` | 400 `Invalid 'input': input cannot be an empty array.` and `Invalid 'input[1]': input cannot be an empty string.`, `param` null, on all three routes | Own wording; accepted on `/models` |
| Model Inference with a non-string `model` | 404 `DeploymentNotFound` | 422 |
| 429 shape | `RateLimitReached`. It also names the region and tier | Own wording |

Not recorded: the error for 2,049 inputs (the probe met the rate limit first) and
per-input token limits.

## 6. Language PII (F7)

**Recorded on 15 December 2026** with an emoji, a combining sequence, a joined
emoji and a flag before an email address.

| Question | Live | Simulator before |
| --- | --- | --- |
| Name of the default `stringIndexType` | `TextElements_v8`. The singular is refused | `TextElement_v8` |
| Its offsets | Each of the four counts as one | Code points |
| `Utf16CodeUnit`, `UnicodeCodePoint` | Accepted | Same |
| Any other value | 400 `InvalidParameterValue` | Same code, own wording |
| Unknown name in `piiCategories` or `excludePiiCategories` | Ignored | 400 |

Not recorded: the errors for a missing or unknown `api-version`.

## 7. Identity, headers and versions (F1, F2)

**Recorded on 15 December 2026**, the second model being `gpt-5.6-luna`.

| Question | Live | Simulator before |
| --- | --- | --- |
| Token for the wrong audience | 401 `{"statusCode": 401, "message": ...}`, no `x-ms-error-code` | `{"error": ...}` with the header |
| Opaque token | 401, the body sent for a bad key | Same body, with the header |
| `api-version` absent or `1999-01-01` on deployment chat and Content Safety | 404 `Resource not found` | 400 when absent, 200 when old |
| `gpt-5.6-luna` | Chat takes a `temperature`, and tools with an effort. Otherwise refuses as `gpt-6.1-terra` does | No rules |
| What a chat request is charged | The model's count of the prompt: 9, 18 and 40 for one, two and four turns, 108 to 118 more with one tool | A quarter of the characters and 8 |

Still open:

- `system_fingerprint` on chat: live sends null, the simulator a string that the
  APIM pairing contract depends on (strict xfail).
- The oldest version each route takes. The simulator uses the first documented
  one; only an absent version and `1999-01-01` were tried.
- The `/models` route's version errors, and whether it takes `2025-04-01`. Only
  `2024-05-01-preview` was tried.
- The 404 for a path no surface has, and the 405 for a wrong method. The
  simulator reuses the 404s recorded for an unserved version and for a project's
  missing embeddings route.
- `redactionPolicies` and `excludePiiCategories` at Language `2025-11-01`, and
  paging of a blocklist's items.
- `usage.prompt_tokens` is still estimated from characters alone, so it is lower
  than live's for several messages, tools or a schema.
