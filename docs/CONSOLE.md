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
`sessionStorage` and sent only to the simulator; **Forget key** removes it.

## What it is and is not

The pages are grouped like the Microsoft Foundry portal so the place to look
is familiar, but this is not a copy of that portal. There are no agents,
evaluations, fine-tuning jobs or model catalogue, because the simulator has
none of them ([SCOPE.md](SCOPE.md)). Controls that exist only here, such as
fault rules, are in a group of their own named **Simulator**.

| Page | Shows | Reads and writes |
| --- | --- | --- |
| Home | Resource name, version, the endpoints to give a client, counts | `/`, `/foundry/management/status` |
| Build › Models | Deployments; for each one its details, an edit form, a chat playground and its recent requests | `/foundry/management/deployments`, `/deployments/{name}`, `/openai/v1/chat/completions` |
| Build › Guardrails | Content filters and blocklists with their items | `/foundry/management/content-filters/{name}`, `/blocklists/{name}`, `/blocklists/{name}/items/{id}` |
| Manage › Operations | Requests, tokens, outcomes and latency over the request log | `/foundry/management/requests` |
| Manage › Quota | Each limited deployment's tokens used in the current 60-second window, requests not yet given back, and the seconds until the token window ends and until every request is given back (the next admission may come sooner; the API does not report it) | `/foundry/management/rate-limits` |
| Simulator › Semantic cache | Entries, hits and misses per deployment, recent events, flush | `/foundry/management/semantic-cache`, `/semantic-cache/events` |
| Simulator › Faults | The fault rule set, edited as JSON | `/foundry/management/faults` |
| Simulator › Reset | Return to the config file's starting state | `/foundry/management/reset` |

A blocklist's items are listed through the Content Safety route
(`/contentsafety/text/blocklists/{name}/blocklistItems`), which takes an API
key, because the management API has no list for them. The page asks for that
key once and shares it with the playground.

The playground sends a real request to the deployment with an API key you
type in, so it is filtered, cached, rate limited and logged like any other.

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

Three files in `app/console/` (`index.html`, `console.css`, `console.js`),
served by the app with no build step, no framework and nothing loaded from
another host, so it works offline and inside the hardened image.
`tests/test_console.py` fails if the page gains an inline script, an
external URL, a use of `innerHTML`, or a stored credential.
