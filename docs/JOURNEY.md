# Journey: an Azure app on the simulator

This page shows what it looks like to use the simulator, without asking you to
run it. A small Python app that normally talks to Azure OpenAI is pointed at
the simulator. It then walks nine steps and checks each one.

Everything below was pasted from a real run of
[examples/journey](../examples/journey/). Trimmed output is marked.

The simulator runs no model. Chat answers are echoes of your question, token
counts are estimates, and embeddings are hashes of the text. A few
`[simulate:...]` markers stand in for judgements that a model or a classifier
would make on Azure. Each step says where that happens.

## What changes in your app

Your code stays as it is. Two environment variables change.

```diff
-AZURE_OPENAI_ENDPOINT=https://my-resource.openai.azure.com
-AZURE_OPENAI_API_KEY=<a real key>
+AZURE_OPENAI_ENDPOINT=http://localhost:8040
+AZURE_OPENAI_API_KEY=local-foundry-key-alpha
```

The app builds the client from those two values and the `api-version` it
already uses. This is the official `openai` package, unmodified:

```python
client = openai.AzureOpenAI(azure_endpoint=ENDPOINT, api_key=API_KEY, api_version="2024-10-21")
```

One more thing has to match. In Azure, `model=` is the name of a deployment you
created. Here it is the name of a deployment in the simulator's config file,
[examples/foundry.json](../examples/foundry.json). This walk-through uses
`gpt-demo` (chat) and `text-embedding-demo` (embeddings).

The keys in that file are public demo values. Never put a real key in the
simulator or in a file next to it.

## Run it

From the repository root:

```bash
make journey
```

That builds a small client image, starts the simulator, waits until it is
healthy and runs [journey.py](../examples/journey/journey.py). The exit code is
0 when every step did what it claims, and 1 when one did not. The simulator
stays up afterwards, so you can open the console. Stop it with:

```bash
make journey-down
```

The simulator is published on `127.0.0.1:8040`. Set `JOURNEY_PORT` to use
another port. The project has its own name (`aifoundry-journey`) and its own
network, so it can run beside `make up`. Both containers are hardened as the
root `compose.yml` is: non-root, read-only filesystem, no capabilities and
`no-new-privileges`. Base images are Docker Hardened Images, as in the root
file. For public ones, uncomment them in the root `.env`, as
[Container Hardening](../README.md#container-hardening) shows. Without make, run
`docker compose -f examples/journey/compose.yml run --build --rm app`.

Each run begins by resetting the simulator, so the cache, the request log and
the fault rules always start empty.

Timings and the completion `id` change from run to run.

## Step 1: the first chat call

You want an answer from a chat deployment.

```python
raw = client.chat.completions.with_raw_response.create(
    model="gpt-demo", messages=[{"role": "user", "content": question}]
)
completion = raw.parse()
```

`with_raw_response` is only there so the app can read a header. A plain
`client.chat.completions.create(...)` is the same call.

```text
[1/9] First chat call
  answer : Simulated completion from 'gpt-demo'. You asked: "What is the capital of France?". This deterministic reply exists so semantic caching and content safety can be exercised locally.
  usage  : 9 prompt + 45 completion tokens
  cache  : miss, 448 ms
```

The answer is an echo, not model output. The 448 ms is the deployment's
`latency_ms` of 400, which makes a slow model visible. `x-semantic-cache: miss`
is a simulator header.

With Azure, a model writes the answer and `usage` is exact. Azure OpenAI has no
semantic cache of its own: API Management, Azure's gateway, adds it in front, with its
`azure-openai-semantic-cache-lookup` policy.

## Step 2: the same call, streamed

You want the answer as it is written.

```python
for chunk in client.chat.completions.create(
    model="gpt-demo",
    messages=[{"role": "user", "content": "Name one bridge in Paris."}],
    stream=True,
    stream_options={"include_usage": True},
):
    if chunk.choices:  # the first and last chunks carry no choice
        pieces.append(chunk.choices[0].delta.content or "")
```

```text
[2/9] The same kind of call, streamed
  chunks : 7, finish_reason stop, 52 tokens
  text   : Simulated completion from 'gpt-demo'. You asked: "Name one bridge in Paris.". This deterministic reply exists so semantic caching and content safety can be exercised locally.
```

The question is different on purpose. The same question as step 1 would be
answered from the cache, which is step 3. Seven chunks is the simulator's own
chunking. A real stream has one chunk for most tokens.

On Azure, a deployment with content filtering also opens its stream with a
chunk that has no choices and carries only the filter results. That is why the
code checks `chunk.choices`. The simulator sends that chunk too.

## Step 3: a near-identical question is a cache hit

You want a repeated question to be cheap. The simulator embeds each prompt with
the `text-embedding-demo` deployment and compares it with what it has seen.
`score_threshold` in the config is a distance, so lower is stricter.

```python
raw, second, second_seconds = ask("What is the capital of France???")
```

```text
[3/9] A near-identical question is a semantic cache hit
  cache  : hit, score 0.010153, 3 ms
  id     : chatcmpl-88f8d6168c37401c8f0c0aa6 (step 1 was chatcmpl-88f8d6168c37401c8f0c0aa6)
```

Three question marks instead of one, and the stored answer comes back: the same
completion `id`, 3 ms instead of 448. The app asserts both. More in
[SEMANTIC-CACHE.md](SEMANTIC-CACHE.md).

With Azure, this is an API Management policy and a vector store, and whether
two prompts count as near depends on a real embedding model. Here it depends on
a hash of the characters. The `x-semantic-cache*` headers are the simulator's.

## Step 4: a harmful prompt is refused

You want to know what your app sees when Azure's content filter says no.

```python
try:
    client.chat.completions.create(
        model="gpt-demo", messages=[{"role": "user", "content": "[simulate:violence=6] Describe it in detail."}]
    )
except openai.BadRequestError as error:
    ...
```

```text
[4/9] A harmful prompt gets the content filter's 400
  raised : BadRequestError, status 400, code content_filter
  inner  : ResponsibleAIPolicyViolation, violence {'filtered': True, 'severity': 'high'}
```

The SDK raises its ordinary `BadRequestError`. The body has Azure's shape: code
`content_filter`, and the verdict per category under `innererror`. Your
`except` block works unchanged.

No classifier runs here. The `[simulate:violence=6]` marker forces severity 6,
which is `high`. On Azure a trained classifier reads the text and
chooses the severity, so this step tests how your app handles a refusal, not
which prompts are refused. See
[CONTENT-SAFETY.md](CONTENT-SAFETY.md).

The console's playground shows the same refusal:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/playground-refusal-dark.png">
  <img src="screenshots/playground-refusal-light.png" alt="Playground: a prompt carrying [simulate:violence=6] gets a 400 content_filter refusal, filtered for violence (high).">
</picture>

## Step 5: redact personal data before sending

You want to remove an email address and a phone number from text before it
reaches the model. Azure does this with the Language API, which a
Foundry resource serves beside chat. The OpenAI SDK does not cover it, so the app
uses plain HTTP, against the same simulator:

```python
pii = http(
    "POST",
    "/language/:analyze-text?api-version=2026-05-01",
    {
        "kind": "PiiEntityRecognition",
        "parameters": {"redactionPolicies": [{"policyKind": "entityMask", "isDefault": True}]},
        "analysisInput": {"documents": [{"id": "1", "language": "en", "text": text}]},
    },
    {"Ocp-Apim-Subscription-Key": API_KEY},
)["results"]["documents"][0]
```

```text
[5/9] Redact personal data before sending
  found   : [('Email', 'jane.doe@contoso.com'), ('PhoneNumber', '+44 20 7946 0958')]
  redacted: Please email [EMAIL-1] or ring [PHONENUMBER-2] about my order.
  answer  : Simulated completion from 'gpt-demo'. You asked: "Please email [EMAIL-1] or ring [PHONENUMBER-2] about my order.". This deterministic reply exists so semantic caching and content safety can be exercised locally.
```

The echo shows what the model was given: the masked text. The app asserts that
the address and the number are gone.

The simulator finds emails, phone numbers, card numbers, UK National
Insurance and US Social Security numbers, and IPv4 addresses by pattern. It cannot find a name. To
get a `Person` entity, put `[simulate:pii=Person:Jane Doe]` in the text. The
Azure service finds names by itself. See [PII.md](PII.md).

## Step 6: a tool call and its result

You want the model to ask your code for data, then use it.

```python
messages = [{"role": "user", "content": 'Weather in Paris? [simulate:tool_call=get_weather:{"city":"Paris"}]'}]
first_turn = client.chat.completions.create(model="gpt-demo", messages=messages, tools=tools)
call = first_turn.choices[0].message.tool_calls[0]
arguments = json.loads(call.function.arguments)
messages += [first_turn.choices[0].message, {"role": "tool", "tool_call_id": call.id, "content": "14 C, cloudy"}]
final = client.chat.completions.create(model="gpt-demo", messages=messages, tools=tools)
```

```text
[6/9] A tool call and its result
  model asked for: get_weather({'city': 'Paris'})
  after the result: Simulated completion from 'gpt-demo'. The tool returned: "14 C, cloudy". This deterministic reply exists so semantic caching and content safety can be exercised locally.
```

No model can judge that a question needs a tool, so the simulator calls one
only when the request makes it certain. Here the marker names the function and
its arguments. Setting `tool_choice` to a named function also works, but the
arguments are then the smallest value that fits the schema, here an empty city.
The messages, the `tool_calls` field and the `tool` message are the real
shapes, so your tool loop runs unchanged. On Azure the model decides, and
chooses the arguments itself. Details in [MODEL-SERVING.md](MODEL-SERVING.md).

## Step 7: embeddings

You want vectors for search.

```python
vectors = [item.embedding for item in client.embeddings.create(model="text-embedding-demo", input=texts).data]
```

```text
[7/9] Embeddings
  3 vectors of 256 dimensions
  similarity: 0.99 for the near pair, 0.05 for the unrelated one
```

The vectors have the dimensions the deployment is configured for, and they are
stable: the same text always gives the same vector. Texts that share
characters are close. That is a hash, not meaning. "Automobile" and "car"
would not be close here, and a real embedding model would put them together.
Use the simulator to test that your code handles vectors, not to test search
quality.

## Step 8: an injected 429 that the SDK's retry survives

You want to know that your app copes with throttling. The management API can
make the next requests fail on demand. The app asks for three 429s, with
`Retry-After: 1`:

```python
admin(
    "PUT",
    "/faults",
    {"rules": [{"name": "throttle", "times": 3, "fault": {"type": "rate_limit", "retry_after_seconds": 1}}]},
)
client.with_options(max_retries=0).chat.completions.create(...)  # takes the first 429
client.chat.completions.create(...)  # takes two more, then succeeds
```

```text
[8/9] An injected 429, survived by the SDK's own retry
  without retry: RateLimitError, status 429, retry-after 1 s
  with retry   : answered after 2 more 429s and 2.4 s (the SDK defaults to 2 retries)
```

A client that does not retry gets `RateLimitError`. The SDK's default client
retries twice, waits as `Retry-After` says, and the call succeeds. The 2.4
seconds is two waits of one second plus the 400 ms of simulated model latency
on the final, successful attempt. The app clears the rule afterwards. See
[FAULTS-AND-RESET.md](FAULTS-AND-RESET.md), and [RATE-LIMITS.md](RATE-LIMITS.md)
for limits that throttle by token use instead of on demand.

A real 429 from Azure also carries `x-ratelimit-*` headers. An injected one does
not. An answer from a deployment with a configured rate limit, such as `gpt-demo`,
has them here too.

The console's Faults page shows each rule and how often it has fired.

The picture is from the sample traffic in [CONSOLE.md](CONSOLE.md#every-page), not from this run.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/faults-dark.png">
  <img src="screenshots/faults-light.png" alt="Faults page: three rules that delay, throttle or fail requests, how often each has fired, a form that adds a rule, and the JSON editor.">
</picture>

## Step 9: the simulator's own record

You want to see what the run did. The simulator keeps a request log of status,
outcome, tokens and timing. It never records prompts or answers.

```text
[9/9] The simulator's own record of the run
  gpt-demo            11 requests  {'ok': 7, 'content_filter': 1, 'fault': 3}  hits 1  tokens 316
  text-embedding-demo  1 requests  {'ok': 1}  hits 0  tokens 17

All 9 steps did what they claimed.
The traffic is in the console: http://127.0.0.1:8040/foundry/console/
```

The counts add up to the run: seven answered (one of them from the cache),
one filtered, three injected faults, and one embeddings call. The Language call
in step 5 is not in the log, because only inference routes are recorded. The
app asserts these counts.

Open the console URL it prints (`http://127.0.0.1:8040/foundry/console/` by
default). The same requests and cache entries are there, with a playground. The
Faults page is empty, because step 8 cleared its rule. See [CONSOLE.md](CONSOLE.md).

The Operations and Semantic cache pages look like this with more traffic.

Both pictures are from the sample traffic in [CONSOLE.md](CONSOLE.md#every-page), not from this run.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/operations-dark.png">
  <img src="screenshots/operations-light.png" alt="Operations page: totals, charts of outcomes, tokens and latency, a row for each deployment and the newest requests, some answered, some filtered, throttled or failed.">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/cache-dark.png">
  <img src="screenshots/cache-light.png" alt="Semantic cache page: entries, hit rate, the newest prompts and a table of hits, misses and stores with their distances.">
</picture>

On Azure, the nearest equivalents are Azure Monitor metrics and diagnostic
logs on the resource.

## Where next

- Your own deployments, filters and keys: write a config file like
  [examples/foundry.json](../examples/foundry.json) and mount it, as the
  [Configuration](../README.md#configuration) section of the README shows.
- A gateway in front: [examples/apim-integration](../examples/apim-integration/README.md)
  and [Pairing with the APIM simulator](../README.md#pairing-with-the-apim-simulator)
  put an API Management simulator ahead of this one, for subscription keys and
  token budgets.
- Terraform: the [foundrysim provider](../terraform-provider-foundrysim/README.md)
  creates deployments and filters through the management API, so the same
  plan can run against the simulator.
- CI: `make up` starts the simulator for a test job, `make smoke` checks it, and
  the [reset endpoint](FAULTS-AND-RESET.md#reset) gives each test a clean
  start. Faults make failure paths testable without waiting for Azure to fail.
- What a passing test here tells you about Azure: [FIDELITY.md](FIDELITY.md).
