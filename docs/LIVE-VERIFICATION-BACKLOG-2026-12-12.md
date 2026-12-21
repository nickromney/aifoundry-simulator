# Live verification backlog, 12 December 2026

The fixes for the [12 December review](FOUNDRY-REVIEW-2026-12-12.md) were made
with no access to a live Foundry resource. Sections 3 to 9 were recorded on 15
December, and section 1 in part. Section 2 is still to do: it changes a live
deployment. Each choice below follows recorded
evidence where it exists, and Microsoft's documentation or the OpenAI SDK
where it does not. This page batches what a single approved capture session
should record to confirm or correct them. Follow [LIVE-CAPTURE.md](LIVE-CAPTURE.md)
for method, consent and sanitisation. Record with `scripts/live_fixture.py
--stable-ids --framing` so ID linkage and raw stream framing survive.

Each row says what the simulator does now, so a capture can be compared
directly. "Test" names where the local behaviour is pinned.

## 1. Rate limits after a quota change (C1)

**Recorded in part on 15 December 2026** from `gpt-5.6-luna`, lowered from 10 to 3
RPM, spent, and lowered to 1, three times. `tests/test_rate_limits.py` replays the
answers at 3 RPM.

| Question | Live | Simulator before |
| --- | --- | --- |
| How soon a lowered limit applies | 10 to 3 had applied when first looked at, after 76 seconds. 3 to 1 had not applied after 459 seconds of steady requests, nor after 216 that began with 75 quiet ones, though Resource Manager listed 1 at once | Next request, and still does |
| When a request is admitted | While less than the limit is owed, so a burst gets one more: four at 3 RPM, eleven at 10 | While a whole request fits |
| `Retry-After` | Until less than the limit is owed | Until a whole request fits |
| What a refusal reports | What is owed without the refused request: `0` or `-1` remaining | With it: always `-1` |
| `x-ratelimit-reset-requests` | Rounded down | Rounded up |

Still open, because the limit of 1 never arrived: whether what is owed is kept
when a lower limit applies, and what a refusal then reports. The simulator keeps
it and reports it unclamped.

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

Errors on listing a conversation's items, and a negative `limit`, are in
[section 8](#8-routes-versions-and-what-the-other-sections-left).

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

The errors for a missing or unknown `api-version` are in section 8.

## 7. Identity, headers and versions (F1, F2)

**Recorded on 15 December 2026**, the second model being `gpt-5.6-luna`.

| Question | Live | Simulator before |
| --- | --- | --- |
| Token for the wrong audience | 401 `{"statusCode": 401, "message": ...}`, no `x-ms-error-code` | `{"error": ...}` with the header |
| Opaque token | 401, the body sent for a bad key | Same body, with the header |
| `api-version` absent or `1999-01-01` on deployment chat and Content Safety | 404 `Resource not found` | 400 when absent, 200 when old |
| `gpt-5.6-luna` | Chat takes tools with an effort. Otherwise refuses as `gpt-6.1-terra` does. It was first read as taking a `temperature`; those requests had effort `none`, where both models take one | No rules |
| What a chat request is charged | The model's count of the prompt: 9, 18 and 40 for one, two and four turns, 108 to 118 more with one tool | A quarter of the characters and 8 |

Still open:

- `system_fingerprint` on chat: live sends null, the simulator a string that the
  APIM pairing contract depends on (strict xfail).
- Paging of a blocklist's items. It needs a blocklist, so a change to the
  resource.
- `usage.prompt_tokens` is still estimated from characters alone, so it is lower
  than live's for several messages, tools or a schema.

## 8. Routes, versions, and what the other sections left

**Recorded on 15 December 2026.** The replies are in
`tests/fixtures/live_routes.json`, from `scripts/live_surface_probes.py --rest`,
and `tests/test_live_surface_replies.py` holds the simulator to them.

| Question | Live | Simulator before |
| --- | --- | --- |
| A version no route serves: `2099-01-01`, `banana` | 404 `Resource not found` on deployment chat, Content Safety, Language and `/models` | 200 for a future date; 400 on Language and `/models` |
| `/models` versions | `2024-05-01-preview` or none. `2025-04-01` is 404 | 400 for none; took `2025-04-01` |
| Oldest versions | Deployment chat refused `2022-12-01` and took `2023-05-15`; Content Safety refused `2023-04-30-preview` and took `2023-10-01` | One earlier each |
| Language versions | `2022-05-01`, `2023-04-01`, `2025-11-01`, `2025-11-15-preview`, `2026-05-01` | The last three |
| A wrong method | 404, as an unknown path | 405 |
| An unknown path | Account: 404 `Resource not found`. Project: 404, no body | Project: a problem document |
| `/models` chat on `gpt-6.1-terra` | The v1 request rules and errors | The Model Inference ones |
| `top_p` and `temperature` on a reasoning model | Refused while reasoning, taken at effort `none` | `top_p` always taken |
| A follow-up's charge | Earlier turns and answers are charged: 979, where the prompt alone is 3 | 3 |
| An unknown conversation | Account: 404 `Resource not found`. Project: 404 `not_found`, or 400 `invalid_parameters` for a malformed id | `Conversation with id ... not found` |
| `redactionPolicies` | A list with exactly one `isDefault: true`. Masks are `[EMAIL-1]`, `[PHONENUMBER-2]`; `noMask` returns the text | An object or a list; `[EMAIL_1]`, a count for each category; no `redactedText` |
| The same at `2025-11-01` | Checked, then ignored. Exclusions apply | 400 for both |

Still open:

- The list operations: `GET /openai/v1/chat/completions` (an empty list),
  and `GET /openai/v1/responses` (400 for an Entra token on the account; a
  project lists its stored responses). Not simulated.
- The first version each route takes, between the dates above.
- `/models` chat on a model that does not reason.

## 9. Conversations, masks and early Language versions

**Recorded on 15 December 2026.** The replies are in
`tests/fixtures/live_last.json`, from `scripts/live_surface_probes.py --last`.

| Question | Live | Simulator before |
| --- | --- | --- |
| Creating a conversation on the account | 404 `Resource not found` | Created |
| `entityMask` for a repeated value | The same number again. Each document starts at 1 | Same |
| `redactionPolicies` at `2022-05-01` and `2023-04-01` | Checked, then ignored | 400 |
| `excludePiiCategories` there | Ignored: the entity is masked | 400 |

Still open:

- The error for 2,049 embeddings inputs. At 1,000 tokens a minute the token limit
  refuses them first.
- Live finds dates (`Now` is a `DateTime`, masked `[DATEANDTIME-1]`). The simulator
  detects none.

## 10. Responses fields, reasoning items and a caller's request id

Found missing on 17 December 2026, and most of them recorded later that day in
`tests/fixtures/live_refusals.json`. The simulator is corrected from them, but for
what [FIDELITY.md](FIDELITY.md) says still differs.

| Question | Simulator now |
| --- | --- |
| A reasoning item with an unknown id, with `store` true and false | 400 `Item with id '...' not found.`, as live |
| The reasoning item of an answer made with `store: false`, sent back with and without `encrypted_content` | Taken either way, as live, when the simulator made the item ([section 12](#12-what-the-corrections-of-17-december-left-as-a-guess)) |
| `user`, `safety_identifier` and `prompt_cache_key`: are they reported back, and how long may they be | Reported back; 400 above 64, 128 and 64 characters, as live |
| `truncation: "auto"`, and an unknown value | Taken and reported; 400 `invalid_value`, as live |
| `include` with each value, and an unknown one | Taken, but for log probabilities; 400 `invalid_value`, as live |
| `text: {"verbosity": "low"}`, and an unknown field in `text` | Taken and reported, as live; 400 `unknown_parameter` |
| A request that sends `x-ms-client-request-id` | The value comes back. Recorded on 17 December 2026: live did the same |
| `apim-request-id` on a reply that no gateway passed on | Always sent |
| Whether a request refused with a 400 counts against the rate limit | Counted and charged, and the 400 does not say so |
| `x-request-id` and `x-ms-region` on a 500 or 503 | Both, on an injected fault |

## 11. Two project Responses refusals the simulator worded as the account does

**Recorded on 17 December 2026, in `tests/fixtures/live_refusals.json`, and
corrected.**

| Request to a project's Responses | Live | Simulator before |
| --- | --- | --- |
| `max_output_tokens` below 16 | The account's error with a `request_id` | No `request_id` |
| A `strict` that is not a boolean, on a tool or a format | 400 `invalid_payload` | The account's `invalid_type` |

## 12. What the corrections of 17 December left as a guess

**Recorded on 18 December 2026, in `tests/fixtures/live_refusals.json`, and
corrected.** `scripts/live_refusal_probes.py` wrote the requests as the groups
`openai`, `other`, `loose` and `kept`; 66 were sent. The temporary deployments
were `gpt-4o-mini` and `Phi-4-mini-instruct`.

| Question | Group | Live | Simulator now |
| --- | --- | --- | --- |
| `/models` chat on an Azure OpenAI model that does not reason: whose errors does it answer with | `openai` | The account's 400s, in OpenAI's words. The `extra-parameters` header changed nothing | The same |
| `logprobs: true` on that model | `openai` | 200, with log probabilities | 400 in the simulator's words: it has none to send |
| An unknown chat field on that model, on the account and `/models` | `openai` | 400 `Unrecognized request argument supplied: ...`, `param` and `code` null, where a reasoning model sent `unknown_parameter` | The same, for a model that does not reason |
| `/models` chat on a second publisher's model | `other` | Not as `Mistral-Large-3`: 200 for an unknown field with any `extra-parameters`, for an unknown `service_tier`, for `logprobs` and for `stream` as `1` or `"true"` | The same, for a model named `Phi-` and a number |
| That model's errors for a wrong value | `other` | 422 on `/models` and on the account: `list_type`, `enum`, `bool_parsing`, and `less_than_equal` with a `temperature` up to 2. Empty `messages` is a 400, `[] is too short - 'messages'` | The same |
| A reasoning item sent back without `encrypted_content`: unstored, stored, and through a project | `kept` | 200, all three. With the one of 17 December, four of four | 200 for an item the simulator made, stored or not |
| A body that is a list or text, on chat and Responses | `loose` | 400 `Request body must be a JSON object.`, with no `param` or `code`; a project's `invalid_payload`, `Expected object, got Array` | The same |
| The same on embeddings | `loose` | 404 `DeploymentNotFound` | The same |
| Chat on the account with an unknown `service_tier`, text for `stream`, `messages` as text or empty, an unknown role, and `temperature: 9` | `loose` | 400 in OpenAI's words: `invalid_value`, `invalid_type`, `empty_array`, `decimal_above_max_value` | The same, on the deployment route as well |
| Embeddings with a number as `input`, and `dimensions` of 0 or of text | `loose` | 400 with the token rate headers, `param` and `code` null | The same |
| More than a minute's tokens at once on deployment-route embeddings | `loose` | 429 `RateLimitReached`, `This request was for Embeddings_Create under Azure OpenAI API version 2024-10-21.` | The same, naming the request's `api-version` |

Still not recorded:

- **From the [20 December invariant audit](INVARIANT-AUDIT-2026-12-20.md).**
  What live does with two conversation items of one `id` (the simulator
  renames the second), with a trailing slash on a project path (redirected
  within the project here), with a strict schema whose `required` names a
  property it does not describe, and with two tools of one name.

- **A blocked prompt on a chat model that does not reason.** The two jailbreak
  requests were written and not sent.
- **`/models` chat with no `model` when only one deployment could answer.** The
  resource has more than one. The simulator refuses it, as live refused
  embeddings.
- **A third publisher.** Three publishers gave three behaviours, so a Llama or
  any other is a guess: the simulator treats it as `Mistral-Large-3`.
- **An old reasoning item.** Each one sent back was under a minute old. Whether
  live forgets one, or one whose response was deleted, is not known.
- **What `Phi-4-mini-instruct` answers.** Its 200 has `prompt_filter_results:
  null`, an empty `tool_calls` and no filter verdict on the choice. The
  simulator's answer there is still shaped as an Azure OpenAI model's.
