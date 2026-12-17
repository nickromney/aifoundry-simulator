# Operator console

The simulator serves a web console at `/foundry/console/`. It shows what the
simulator is doing and lets you change it without writing curl commands.

```bash
make up
open http://localhost:8020/foundry/console/
```

The menu is on the left, and each page's sections stack top to bottom, as in
the Azure portal and apim-simulator's console; only small tiles and charts sit
side by side. Below about 1,000px wide the menu moves to the top. The files are
sent with `Cache-Control: no-cache`, so a restarted simulator never shows an old
page.

The first management call asks for the admin key. With the example config
that is `local-foundry-admin-key`. The key is kept in the tab's
`sessionStorage` and sent only to the simulator; **Forget admin key** removes it.

## What it is and is not

The pages are grouped like the Microsoft Foundry portal so the place to look
is familiar, but this is not a copy of that portal. There are no agents,
evaluations, fine-tuning jobs or model catalogue, because the simulator has
none of them ([SCOPE.md](SCOPE.md)). Controls that exist only here, such as
fault rules, are in a group of their own named **Simulator**.

| Page | Shows | Reads and writes |
| --- | --- | --- |
| Home | Resource name, version, the endpoints to give a client, counts | `/`, `/foundry/management/status` |
| Build › Models | Deployments, and a form that creates one; for each one its details, an edit form, a chat playground and its recent requests | `/foundry/management/deployments`, `/deployments/{name}`, `/openai/v1/chat/completions` |
| Build › Guardrails | Content filters, edited in a form or as JSON, and blocklists with their items | `/foundry/management/content-filters/{name}`, `/blocklists/{name}`, `/blocklists/{name}/items/{id}` |
| Manage › Operations | Requests, tokens, outcomes and latency over the request log | `/foundry/management/requests` |
| Manage › Quota | Each limited deployment's tokens used in the current 60-second window, requests not yet given back, and the seconds until the token window ends and until every request is given back (the next admission may come sooner; the API does not report it) | `/foundry/management/rate-limits` |
| Simulator › Semantic cache | Entries, hits and misses per deployment, recent events, flush | `/foundry/management/semantic-cache`, `/semantic-cache/events` |
| Simulator › Faults | The fault rules: add or remove one, or edit the set as JSON | `/foundry/management/faults` |
| Simulator › Reset | Return to the config file's starting state | `/foundry/management/reset` |

A blocklist's items are listed through the Content Safety route
(`/contentsafety/text/blocklists/{name}/blocklistItems`), which takes an API
key, because the management API has no list for them. The page asks for that
key once and shares it with the playground.

The playground sends a real request to the deployment with an API key you
type in, so it is filtered, cached, rate limited and logged like any other.
It asks for the key above the chat. Tick **Stream** to send `stream: true` and
show the answer as its events arrive.

Auto-refresh reads each page again every 5 seconds and changes only what
differs, so scrolling, keyboard focus and selected text stay put. It waits
while a form is being edited or a delete is waiting for its second click.

## Every page

`make screenshots` takes these pictures from a simulator with about 70 seconds of
sample traffic. Its port, 8022, and the `gpt-limited` deployment and `strict` filter
belong to that sample; `make up` uses port 8020 and has neither.

### Home

Copy an endpoint into your app from here.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/home-dark.png">
  <img src="screenshots/home-light.png" alt="Console home page: the three endpoints to give a client, counts of deployments, filters and blocklists, a curl example and the resource.">
</picture>

### Models

Each deployment, with the settings that take effect.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/models-dark.png">
  <img src="screenshots/models-light.png" alt="Models page: a table of four deployments with model, content filter, token and request limits, and whether the semantic cache is on.">
</picture>

A deployment's **Details** tab. **Edit** changes it without a restart.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/deployment-details-dark.png">
  <img src="screenshots/deployment-details-light.png" alt="Details of the gpt-limited deployment: endpoint addresses, model, content filter, rate limits and cache settings.">
</picture>

The **Playground** tab, with the same question sent twice.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/playground-answer-dark.png">
  <img src="screenshots/playground-answer-light.png" alt="Playground: the same question sent twice. The first answer is a cache miss after about 400 ms, the second a cache hit after a few milliseconds. Both echo the question.">
</picture>

The playground again, with a prompt that the content filter refuses.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/playground-refusal-dark.png">
  <img src="screenshots/playground-refusal-light.png" alt="Playground: a prompt carrying [simulate:violence=6] gets a 400 content_filter refusal, filtered for violence (high).">
</picture>

The **Monitor** tab: one deployment's requests.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/deployment-monitor-dark.png">
  <img src="screenshots/deployment-monitor-light.png" alt="Monitor tab of the gpt-demo deployment: its own totals, cache hit rate and recent requests.">
</picture>

### Guardrails

Content filters, blocklists, and what they have blocked.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/guardrails-dark.png">
  <img src="screenshots/guardrails-light.png" alt="Guardrails page: two content filters with their thresholds, a blocklist with three items, and a table of blocked prompts.">
</picture>

### Operations

Every deployment's requests, including ones that were filtered, throttled or failed.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/operations-dark.png">
  <img src="screenshots/operations-light.png" alt="Operations page: totals, charts of outcomes, tokens and latency, a row for each deployment and the newest requests, some answered, some filtered, throttled or failed.">
</picture>

### Quota

How much of its limits a deployment has used.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/quota-dark.png">
  <img src="screenshots/quota-light.png" alt="Quota page: three limited deployments. gpt-limited has used 250 of 300 tokens and 10 of 10 requests, with the seconds until each is given back.">
</picture>

### Semantic cache

What is cached, and the distance behind each hit or miss.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/cache-dark.png">
  <img src="screenshots/cache-light.png" alt="Semantic cache page: entries, hit rate, the newest prompts and a table of hits, misses and stores with their distances.">
</picture>

### Faults

Rules that make requests slow or fail, with a count of how often each fired.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/faults-dark.png">
  <img src="screenshots/faults-light.png" alt="Faults page: three rules that delay, throttle or fail requests, how often each has fired, a form that adds a rule, and the JSON editor.">
</picture>

### Reset

Back to the config file's starting state.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="screenshots/reset-dark.png">
  <img src="screenshots/reset-light.png" alt="Reset page after a reset: what was dropped and a note that the simulator was reset.">
</picture>

## The request log

Operations and each deployment's Monitor tab read
`GET /foundry/management/requests`. Every request that reaches an inference
route's runner leaves one record:

```json
{
  "sequence": 12,
  "at": 1796940000.123,
  "deployment": "gpt-demo",
  "operation": "chat.completions",
  "status": 200,
  "outcome": "ok",
  "duration_ms": 0.412,
  "total_tokens": 57,
  "cache": "miss",
  "stream": false
}
```

- `outcome` is `ok`, `content_filter` (the prompt filter refused it),
  `rate_limited`, `fault` (a fault rule answered) or `error`.
- `total_tokens` is what the answer's `usage` reports: 0 for a semantic-cache
  hit and for anything refused. It is not what the rate limit was charged.
- `duration_ms` is the time to build the response, including simulated
  latency. A streamed answer is already rendered when it starts, so this
  does not include the time a client takes to read it.
- The log keeps the newest 1,000 records in memory. Prompts and answers are
  never recorded. `?limit=` (1 to 1,000, default 100) and `?deployment=`
  narrow the list; `summary` always covers every record still held.
- `DELETE /foundry/management/requests` empties it, and so does a reset.

Requests that stop before a deployment is resolved (no key, an unknown
deployment) are not in the log, and neither are Content Safety or Language
calls. Azure reports the same things as the metrics `ModelRequests`,
`TotalTokens` and `TimeToResponse`; the names here are the simulator's own.

## How it is built

Four files in `app/console/` (`index.html`, `console.css`, `console.js`, `icon.svg`),
served by the app with no build step, no framework and nothing loaded from
another host, so it works offline and inside the hardened image.
`tests/test_console.py` fails if the page gains an inline script, an
external URL, a use of `innerHTML`, or a stored credential. `make test-console`
uses the pages in headless Chromium, and is part of `make local-ci`.
