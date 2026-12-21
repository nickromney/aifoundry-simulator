# Fault rules and reset

Two management endpoints exist for tests rather than for emulating Azure:
fault rules make the inference surfaces fail or slow down on demand, and
reset returns the simulator to the state its config file describes. Both are
admin-key gated like the rest of `/foundry/management/*`. Neither has an
Azure counterpart.

## Fault rules

`/foundry/management/faults` is one resource holding an ordered rule set.

| Method | Effect |
| --- | --- |
| `GET` | The seed and the rules, each with a `fired` count |
| `PUT` | Replace the whole rule set and zero the counts |
| `DELETE` | Remove every rule |

```json
{
  "seed": 42,
  "rules": [
    {
      "name": "throttle-first-two",
      "deployment": "gpt-demo",
      "times": 2,
      "fault": {"type": "rate_limit", "retry_after_seconds": 5}
    },
    {
      "name": "flaky-and-slow",
      "probability": 0.2,
      "latency_ms": 800,
      "fault": {"type": "service_unavailable"}
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `name` | Required, unique within the set |
| `deployment` | Deployment the rule applies to; omitted or `null` means any. Must name a loaded deployment |
| `probability` | Chance from 0 to 1 that the rule fires for a matching request. Default 1 |
| `times` | Stop firing after this many hits. Omitted means no limit |
| `latency_ms` | Delay added before the answer, up to 600,000 |
| `fault` | The failure that replaces the answer. Omitted means the request is only delayed |

A deployment that a rule names cannot be deleted: the DELETE answers 409
until the rule is removed, as it does for a deployment a semantic cache uses.

A rule needs `latency_ms`, `fault`, or both. Unknown fields, at either level,
are refused with 422 `InvalidFaultRules`, and a refused `PUT` leaves the
previous rule set in place. A set holds at most 64 rules.

### Fault types

| `type` | Status | `error.code` | Extra headers |
| --- | --- | --- | --- |
| `rate_limit` | 429 | `429` | `Retry-After`, `retry-after-ms` from `retry_after_seconds` (default 1) |
| `server_error` | 500 | `InternalServerError` | |
| `service_unavailable` | 503 | `ServiceUnavailable` | |

Every injected answer uses the Azure resource error envelope
(`{"error": {"code", "message"}}` with `x-ms-error-code`) and carries
`x-foundry-injected-fault: <type>`, so a test can tell an injected failure
from a real one. The status codes and the `Retry-After` header are what a
client's retry logic or a gateway's retry and circuit-breaker policies key
on. The bodies are **adapted**: the messages are the simulator's own, the
envelope is the same on all three route families, and the `x-ratelimit-*`
headers Azure OpenAI sends are not emitted.

### How a request is matched

Each chat, embeddings and Responses request, on the Azure OpenAI, Foundry v1
and Model Inference routes, is checked once, after authentication and
deployment resolution. A fault therefore never hides a 401, a
`DeploymentNotFound` or a `model_not_found`, and those requests do not count
as fired. Content Safety, Language, model listing, stored-response retrieval
and the management API are outside fault rules.

Rules are tried in order. A rule fires when its `deployment` matches, its
`times` budget is not spent and its `probability` roll passes, and a firing
rule adds its `latency_ms`. A latency-only rule lets the walk continue, so
delays from several rules add up. The first firing rule with a `fault` ends
the walk: its fault is returned after the summed delay, and later rules are
not consulted, so faults never stack. A fault fires before the request body
is validated and before the semantic cache is consulted. The sibling
apim-simulator's backend fault rules are walked the same way.

`seed` seeds the generator behind the `probability` rolls. With a fixed seed
and a fixed order of requests the same requests fail on every run; `null`
gives a different sequence each time. A `PUT` restarts the sequence.

The rule's `latency_ms` is separate from a deployment's own `latency_ms` and
from `FOUNDRY_LATENCY_MS`: those model the time a generation takes and apply
only to cache misses, while a rule's delay applies to every matching request.

## Reset

`POST /foundry/management/reset` takes no body (one that is sent is
ignored). It re-reads the config file and replaces the runtime state with a
fresh one:

- deployments, content filters, blocklists and blocklist items written
  through the management API or the Content Safety blocklist routes go back
  to what the file declares
- the semantic cache, its events and counters, the content-safety counters
  and stored Responses are emptied
- fault rules are removed
- a `public_key_file` is read again when a token next needs it
- [rate-limit](RATE-LIMITS.md) windows are emptied

```json
{
  "reset": true,
  "resource": "local-foundry",
  "deployments": 3,
  "content_filters": ["default"],
  "blocklists": ["demo-blocklist"],
  "cleared": {"semantic_cache_entries": 4, "stored_responses": 1, "fault_rules": 2}
}
```

Reset reads the file as it is now, so an edit made since startup is picked
up, including to `name`, `auth` and the root settings a restart would
otherwise be needed for. If the file no longer loads, reset returns 409
`BaselineInvalid` and changes nothing.

Two things survive a reset: the uptime `/foundry/startup` reports, and the
cache of signing keys fetched from trusted issuers. A request in flight when
reset runs finishes against the state it started with, and its answer is not
added to the new cache.

## CLI

```bash
foundrysim faults
foundrysim faults-set rules.json
foundrysim faults-clear
foundrysim reset
```
