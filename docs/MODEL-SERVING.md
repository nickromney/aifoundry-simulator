# Model serving

This simulator implements a deliberately small, honest slice of Microsoft
Foundry (formerly Azure AI Foundry) model serving. It is useful for testing clients and gateways that
need the route, validation, response, streaming, and error contracts. It is
not a model-quality benchmark and it does not host agents.

## Identity and routing

The JSON config has two distinct names:

```json
{
  "name": "gpt-demo",
  "model": "gpt-4o-mini",
  "kind": "chat"
}
```

`name` is the deployment identity. It is used in the deployment URL, the v1
request `model`, and every inference response `model`. Routing never uses the
underlying `model`. It does select the model's rules (`app/model_rules.py`:
reasoning efforts, refused parameters), and with the deployment's
`model_version` it sets the `x-ms-served-model` response header. This matches
Azure's deployment-based routing, and the response body still carries only the
deployment name.

## Implemented surfaces

| Surface | Implemented behavior |
| --- | --- |
| Azure OpenAI deployment routes | Text chat completions and text embeddings; `api-version` is required. Without one, or with one before `2023-03-15` for chat or `2022-12-01` for embeddings, or dated in the future, the answer is live's 404 `Resource not found`; other dates are not checked against a list. |
| Foundry v1 | Chat completions, embeddings, text-only Responses, conversations, and model catalog; `api-version` is optional and accepts `v1` or `preview` when supplied. |
| Azure AI Model Inference | Chat and embeddings at `api-version=2024-05-01-preview` or with no version; live answered any other, `2025-04-01` included, with 404 `Resource not found`. An Azure OpenAI model's chat has the v1 request rules and errors, as live; another publisher's has the ones recorded for `Mistral-Large-3` or, for a Phi model, `Phi-4-mini-instruct`. `model` is required, as live. |

Chat supports text messages, stop sequences, token limits, deterministic
sampling-field validation, and OpenAI-style SSE. Embeddings support string or
string-array input, configured-dimension reductions, and `float` or `base64`
encoding. As live does, an empty string on its own is embedded for 0 tokens; an
empty array, or an empty string in an array, is a 400. Token arrays and other embedding encodings are rejected explicitly.

## Responses

Responses supports text input, `instructions`, metadata, token limits,
`store`, and synchronous or streaming output. Stored responses can be:

- retrieved with `GET /openai/v1/responses/{id}`;
- inspected with `GET /openai/v1/responses/{id}/input_items`, newest first, 20 at
  a time, with `limit` up to 100, `order` and `after`. Live ignored `before`, and
  so does the simulator;
- deleted with `DELETE /openai/v1/responses/{id}`.

Cancellation is exposed for contract completeness. Since this simulator has
no background execution, a completed response returns
`response_not_in_progress`; `background` requests are rejected at creation.
Stored state is process-local and disappears on restart. Streaming emits the
text Responses event family (`response.created`, output-item/content-part
events, text deltas, and `response.completed`) and does not use chat's
`data: [DONE]` framing.

A response can continue from an earlier one. `previous_response_id` names a
stored response, and its turns and answer go in front of the new input; an
unknown id is a 400 `previous_response_not_found`, and one that is not an id at all
is a 400 too. A conversation is the named form: create one at
`POST /api/projects/{project}/openai/v1/conversations`, send `conversation` with
each request, and the request's input and output are appended to it. Send one
or the other, not both. `instructions` are never carried over.

Through a project endpoint most errors are the account's with a `request_id`.
Recorded exceptions: effort `max`, an `input` of the wrong type and a malformed
previous id are 400 `invalid_payload`, a malformed conversation id is
`bad_request`, an unknown conversation is 400 instead of 404, and embeddings is a
404 because a project has no such route. Reading an unknown conversation is a 404
`not_found` through a project, and a malformed id 400 `invalid_parameters`.

Only a project serves conversations. On the account, creating or reading one is
the 404 of a path that does not exist, recorded on 15 December 2026; the
simulator answers every conversation route there the same way. It keeps one set
of conversations for all projects, and a Responses request on the account can
still name one made through a project. What live does with that was not recorded.

An unknown path, or a known one with the wrong method, is 404 `Resource not
found`, and through a project a 404 with no body. Live also lists: `GET
/openai/v1/chat/completions` was an empty list, `GET /openai/v1/responses` a 400
for an Entra token on the account, and a project listed its stored responses.
None of those is simulated; each is a 404 here.

## Function calling and structured output

No model runs, so nothing can judge that a prompt needs a tool. A function is
called only when the request makes it certain:

| Request | Result |
| --- | --- |
| `tool_choice` names a function | That function is called |
| `tool_choice: "required"` | The first declared tool is called |
| Last user message has `[simulate:tool_call=get_weather]` | `get_weather` is called, if declared |
| Last user message has `[simulate:tool_call=get_weather:{"city":"Paris"}]` | Called with those arguments |
| Anything else, or `tool_choice: "none"` | The usual text answer |

The first trigger in the message is the one read, and its arguments are the
one JSON object after the colon. If that is not JSON, holds `NaN` or
`Infinity`, or is not followed by `]`, the tool is still called while a `}]`
comes later in the message, with arguments built from the schema. Two tools
declared with one name are the first of them.

Without arguments in the trigger, the arguments are the smallest value that
fits the function's `parameters` schema: required properties only, `""` for a
string (or a sample of its `format`, or enough of `x` for its `minLength`), the
first `enum` value, `minimum` or `0` for a number. A `pattern` is not met. Send the tool's
result back (a `tool` message on chat, a `function_call_output` item on
Responses) and the next answer is `The tool returned: "<result>"`.

```bash
curl -s "http://localhost:8020/openai/v1/chat/completions" \
  -H "api-key: local-foundry-key-alpha" -H "content-type: application/json" \
  -d '{"model":"gpt-nofilter","tool_choice":"required",
       "messages":[{"role":"user","content":"Weather in Paris?"}],
       "tools":[{"type":"function","function":{"name":"get_weather",
         "parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]}' \
  | jq -c '.choices[0].message.tool_calls[0].function'
# {"name":"get_weather","arguments":"{\"city\":\"\"}"}
```

Chat streams a call as `delta.tool_calls` chunks and finishes with
`tool_calls`; the opening delta carries the role, the call's id and its name, as
a live stream does. Responses returns a `function_call` output item and streams
`response.function_call_arguments.delta` and `.done`.

A chat stream with content safety on starts, as live, with a chunk holding only
`prompt_filter_results`, an empty `id`, `object` and `model`, and `choices: []`.
A client that reads `choices[0]` of every chunk has to skip it.

`response_format` (chat) and `text.format` (Responses) take `json_object`,
which returns `{"simulated":true,"model":...,"prompt":...}`, and `json_schema`,
which returns the smallest value that fits the schema, with properties in the
order the schema lists them. An answer is built from at most 10,000 values:
past that, the arrays and objects still being filled are left short, so a
schema of nested `minItems` cannot ask for megabytes. A schema whose nested shape is wrong (a
`required` that is not a list of strings, a `properties` that is not an
object of schemas) is a 400 before any output, streamed or not. Its code is
`invalid_json_schema` on Responses, `null` on chat, and
`invalid_function_parameters` for a function tool on either.

With `strict: true` the schema must also fit the strict subset, which follows
what a live `gpt-6.1-terra` took on 15 December 2026
(`tests/fixtures/live_schema.json`), not the smaller subset in Microsoft's
structured output guide:

- an object root, with `additionalProperties: false` and every property
  required on each object;
- a `type` on every schema that is not a `$ref`, an `anyOf` or an `enum`;
- `pattern`, `patternProperties`, `minLength`, `maxLength`, `minimum`,
  `maximum`, `exclusiveMinimum`, `multipleOf`, `minItems` and `maxItems` are
  taken, and so is `format` with a name OpenAI lists (`date-time`, `uuid`, ...);
- `allOf`, `oneOf`, `not`, `if`, `uniqueItems`, `contains`, `propertyNames`,
  `minProperties`, `dependentRequired` and their relatives are refused;
- at most 10 levels of objects, not counting arrays, and 5,000 properties. The
  property limit is OpenAI's documented one; live was not taken past 101;
- `$ref` only within the schema, and it must resolve. Without `strict`, live
  took references that name nothing or loop, and so does the simulator.

Each refusal names the rule, in the live wording where it was recorded. The
two endpoints differ in two ways:

| Request | Account endpoint | Project endpoint |
| --- | --- | --- |
| Responses function tool with no `strict` | Closed, every property required, reported as `strict: true` | Left as it is, reported as `strict: false` |
| Strict `text.format` with an object missing `additionalProperties` | 400 | The object is closed and the request answered |

A token limit cuts structured output and call arguments mid-JSON, as it cuts
text: chat finishes with `length`, and Responses is `incomplete`, with the
message or `function_call` item `incomplete` too. `max_output_tokens` below 16
is a 400. On chat, a reasoning model's budget too small to start the answer is a
400 `Could not finish the message`: live refused 1 for text, 4 for a JSON schema
and 8 for a call. Strict chat formats are never served from the semantic cache, because
its key sorts JSON keys and would alias two property orders.

## Reasoning

Send `"reasoning": {"effort": "low"}` on Responses or `"reasoning_effort":
"low"` on chat. Each effort spends a fixed number of tokens before the answer:

| `none` | `minimal` | `low` | `medium` | `high` | `xhigh` | `max` |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | 16 | 48 | 128 | 256 | 512 | 1,024 |

The numbers are the simulator's own; a real model decides for itself. A live
`gpt-6.1-terra` spent 10 to 49 tokens on one-line prompts at `low`. `max` is
for Responses only, as on Azure.

Any deployment takes an effort. A deployment is a reasoning model, with that
model's own parameter rules, when its `model` is listed in
`app/model_rules.py`. `gpt-6.1-terra` has the rules a live deployment showed on 11
December 2026, in the same error shapes. `gpt-5.6-luna`, recorded on 15 December,
differs in one: its chat takes function tools with an effort. The sampling
settings depend on the effort: both models refused them while reasoning.

| Request | Reply |
| --- | --- |
| Responses with `temperature` or `top_p`, unless the effort is `none` | 400 `Unsupported parameter`, code `null` |
| Responses with `max_tokens` | 400 `unknown_parameter` |
| Responses with effort `minimal` | 400 `unsupported_value`, listing `none` to `max` |
| Responses with `reasoning.summary: "auto"` | Answered; `reasoning.summary` is reported as `detailed` and the item's summary is empty |
| Chat with `max_tokens` | 400 `unsupported_parameter`: use `max_completion_tokens` |
| Chat with a `temperature` other than 1, unless the effort is `none` | 400 `unsupported_value` |
| Chat with a `top_p` other than 1, unless the effort is `none` | 400 `unsupported_parameter` |
| Chat with effort `minimal` or `max` | 400 `unsupported_value`, listing `none` to `xhigh` |
| Chat with function tools and an effort other than `none`, or no effort | 400, `param: reasoning_effort` |
| Either, with no effort | Runs at the default, `medium`, which Responses reports |

The default effort does not always spend its 128 tokens. The live model spent
nothing on "Return pong." or on a request it answered with a function call, and
reasoned about questions, so the simulator's rule is: the default is spent when
the last user message contains a `?` and no tool is called. An effort the
request names is always spent.

Deployments of any other model, the example config's included, have no such
rules. The Model Inference route (`/models/chat/completions`) has the chat rules.

- A Responses answer starts with a `reasoning` item (`summary` and `content`
  empty), so the message is `output[1]`, not `output[0]`. Streaming opens and
  closes that item before the message's events, as a live stream does.
- The tokens are in `output_tokens` and `output_tokens_details.reasoning_tokens`
  (chat: `completion_tokens` and `completion_tokens_details`). A deployment's
  rate limit is not charged for them: like Azure's, it charges an estimate of the
  prompt when the request arrives ([RATE-LIMITS.md](RATE-LIMITS.md)).
- They count towards `max_output_tokens` or `max_completion_tokens`. If they use
  all of it there is no answer: Responses returns 200 `incomplete` with only the
  reasoning item, and chat returns empty content with `finish_reason: "length"`.
- Reasoning items can be sent back as input and are kept in conversations. They
  add nothing to the next prompt.
- A reasoning item in a Responses `input` must be one the simulator made, or
  carry an `encrypted_content`, which it takes unread. Any other is a 400 naming
  `input`. This is **adapted**. The error is live's for an id it never made,
  `Item with id '...' not found.` Live took back its own item without
  `encrypted_content` from a stored answer, from an unstored one and through a
  project. The simulator remembers the last 10,000 it made, whether or not the
  answer was stored. Items added to a conversation are not checked.

Some things a real reasoning model does are not simulated. It decides for
itself how long to think, and may spend nothing even at a named effort. A
deployment of a model that is not listed has no default effort and reasons only
when asked. An item's `encrypted_content` is made up, and the `response_id` live
items carry is left out. A
`reasoning.summary` other than `"auto"` on a listed model is refused, and so are
`reasoning.context` and `reasoning.mode` unless they have the values every reply
reports, `all_turns` and `standard`.

```bash
curl -s "http://localhost:8020/openai/v1/responses" \
  -H "api-key: local-foundry-key-alpha" -H "content-type: application/json" \
  -d '{"model":"gpt-nofilter","input":"Hello","reasoning":{"effort":"low"},"max_output_tokens":16}' \
  | jq -c '[.status, [.output[].type], .usage.output_tokens_details]'
# ["incomplete",["reasoning"],{"reasoning_tokens":16}]
```

## Smaller v1 inputs

- `service_tier` is checked and reported back; `auto` is reported as `default`.
  Responses reports `default` when the request names none, as live does; chat
  reports only a tier the request names.
- A Responses reply also has what the account endpoint reports for fields the
  request left out: `background: false`, `top_logprobs: 0`, the two
  penalties at `0.0`, and `max_tool_calls`, `moderation`, `prompt_cache_key`,
  `safety_identifier` and `user` as `null`. `text.verbosity` is `medium` and
  `tool_choice` is `auto` unless the request names one. A
  reasoning model's deployment reports `temperature: 1` and `top_p: 0.98` when
  they are not sent; any other reports `null`.
- Responses takes these fields, which change nothing here. This is **adapted**:
  a value of the wrong type or an unknown one is refused as live refused it.
  - `user`, `safety_identifier` and `prompt_cache_key`: any string, reported back.
    `safety_identifier` may be 128 characters long and the others 64, as live.
    `cached_tokens` is always 0.
  - `truncation`: `auto` or `disabled`, reported back. There is no context window
    to run out of, so `auto` never drops a turn.
  - `include`: the values for hosted tools and images, which no answer here has:
    `code_interpreter_call.outputs`, `computer_call_output.output.image_url`,
    `file_search_call.results`, `message.input_image.image_url`,
    `web_search_call.action.sources` and `web_search_call.results`. Also
    `reasoning.encrypted_content`, which every reasoning item has here anyway, as
    live; its value is made up.
  - `text.verbosity`: `low`, `medium` or `high`, reported back. No answer is
    shorter or longer for it.
- Responses refuses these with `parameter_not_supported`, because the answer would
  lack what they ask for, or because nothing here does what they set:
  - `include` with `message.output_text.logprobs`;
  - `background`, `context_management`, `max_tool_calls`, `moderation`, `prompt`,
    `prompt_cache_retention`, `stream_options` and `top_logprobs`.
- Every 200 from a model route carries `x-ms-served-model`, the
  model and its version (`gpt-6.1-terra-2026-10-26`), when the version is known:
  the deployment sets `model_version`, or its model is listed in
  `app/model_rules.py`. No refusal carries it.
- `model: "auto"` is Azure's model router. Here the first chat deployment
  answers and its name is the response's `model`.
- `/api/projects/{project}/openai/v1/...` is the Foundry project endpoint. It
  serves the same v1 API, without embeddings, for any project name.

## Explicit boundaries

The following are not implemented and therefore return a structured
`parameter_not_supported` error rather than being silently ignored:

- hosted tools: file search, code interpreter, web search, computer use, MCP;
- image, audio, and other multimodal content;
- background jobs, compaction, reasoning summaries and encrypted reasoning;
- the Responses fields listed under [Smaller v1 inputs](#smaller-v1-inputs);
- agent hosting or orchestration;
- durable response storage and cross-instance state.

A field the service itself does not know is refused in the service's words
instead, as `unknown_parameter`.

On Model Inference routes, the `extra-parameters` request header changes
nothing. Microsoft documents `error`, `drop` and `pass-through`; both models
recorded on 17 December 2026 refused an unknown chat field with each of them, and
embeddings took one with each. That is a statement about this one header, not a
decision about real models. Whether the simulator should ever call one is an
open, unaccepted question, written up as the proposed
[ADR 0003](adr/0003-optional-remote-model-adapter.md). A Model
Inference chat refusal depends on the publisher of the deployment's `model`. An
Azure OpenAI model refuses as it does on `/openai/v1`. Another publisher's sends
the 422 recorded for `Mistral-Large-3`, not the one Microsoft documents: `error`
holds `code` (`Invalid input`), `status`, `message` and `details`, each with its
`loc`. For an unknown field the same details are JSON text in `message`. A Phi
model takes an unknown field instead, as `Phi-4-mini-instruct` did, and sends
that 422 on `/openai/v1` too. Embeddings on `/models` are refused as on
`/openai/v1`.

## Determinism

The local engine echoes the last user message and estimates tokens at roughly
four characters per token. Temperature, top-p, penalty, and seed fields are
type/range checked for client compatibility, but do not make the local reply
random. Embeddings are deterministic feature-hash vectors. These adaptations
are intentional and are kept separate from the wire-level fidelity claims.
