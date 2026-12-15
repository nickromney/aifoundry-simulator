# ADR 0004: Deployments carry their own rate limits

- Status: proposed
- Date: 2026-12-08
- Deciders: repo maintainer

## Context

[ADR 0001](0001-simulate-the-services-apim-defers-to.md) left token rate
limits and quotas out, as gateway concerns that belong to the sibling
apim-simulator. That still holds for limits a gateway applies per
subscription, product or key.

A deployment's own TPM and RPM are a different thing. Azure OpenAI enforces
them at the resource, whatever is in front of it, and the 429 with
`Retry-After` that results is exactly what a gateway's retry,
circuit-breaker and backend-pool policies exist to handle. With a backend
that can never throttle, those policies could only be exercised with
operator fault rules, which fail on a schedule rather than because load
exceeded a quota.

A survey of other LLM simulators (Microsoft's archived aoai-api-simulator,
Dev Proxy's language-model rate limiting, CopilotKit's aimock) found a
per-deployment token limiter with faithful 429s to be the feature gateway
testers rely on most.

## Decision

1. A deployment may declare `tokens_per_minute` and `requests_per_minute`.
   Both are optional, and a deployment with neither behaves as before.
2. Limits are enforced on the inference routes after authentication and
   deployment resolution, over fixed windows per deployment: 60 seconds for
   tokens, and 60 seconds or a shorter `request_window_seconds` for requests
   (added 2026-12-11, after Azure listed a live deployment as renewing every 10).
   **Amended 2026-12-12:** requests no longer have a fixed window. A live
   deployment gave them back one at a time (`Retry-After: 6` at 10 a minute), so
   an admitted request is owed and one is given back every
   `60 / requests_per_minute` seconds, with at most a window's worth owed at
   once. A fixed window could only send that `Retry-After` untruthfully: a
   caller who waited 6 seconds would be refused again. Tokens keep their window.
   **Amended 2026-12-15:** a request is admitted while any part of one is left,
   and a refused request is not counted in the headers. A live deployment at 3 a
   minute answered a fourth request two seconds into a burst, and the 11 December
   bursts at 10 a minute had each answered eleven.
3. Requests are counted at admission. Tokens are charged from the answer's
   reported usage, after it is generated.
   **Amended 2026-12-12:** tokens are charged when the request arrives, for an
   estimate of its prompt, and a request whose estimate does not fit is refused
   before it runs. Every recorded live reply was charged a quarter of its
   prompt's characters (8 more on chat) and nothing for its answer, so charging
   reported usage made `x-ratelimit-remaining-tokens` wrong on every answer and
   let through the one request Azure refuses.
   **Amended 2026-12-15:** the 8 on chat was one message's share. More
   recordings showed that chat is also charged for each message, its tools and
   its schema ([RATE-LIMITS.md](../RATE-LIMITS.md#what-differs-from-azure)).
4. A refused request gets 429 with `Retry-After`, `retry-after-ms` and the
   `x-ratelimit-*` headers; an answered one gets the `x-ratelimit-*` headers.
5. The contract is labelled **adapted** where admission differs from Azure
   ([RATE-LIMITS.md](../RATE-LIMITS.md) lists how).
6. Gateway-applied limits stay out of scope here.

## Consequences

- ADR 0001's exclusion now reads as "limits a gateway applies", not "any
  rate limit".
- Charging after the answer kept the limiter out of request parsing and
  made the count equal to the `usage` a caller sees, at the cost of
  admitting the request that crosses the limit. Since the amendment the route
  reads the body once more to estimate it, only for a deployment with a token
  limit, and the count no longer equals `usage`: output and reasoning tokens
  are not charged, as they were not live.
- The fixed token window is easy to reason about in a test, and a test can move
  the limiter's clock, but it does not reproduce Azure's burst behaviour.
- Since the amendment, a spent request limit recovers one request at a time
  rather than all at once, so a test that waited a full window still passes and
  one that counted on a refusal until the window's end does not.
- The Terraform provider's deployment resource does not know the two new
  fields. A deployment it writes has no limits, and limits set another way
  are removed by its next apply.
  **Amended 2026-12-12:** this is out of date. `terraform-provider-foundrysim/internal/provider/resources.go`
  now has `tokens_per_minute`, `requests_per_minute` and `request_window_seconds`
  on `foundrysim_deployment`, along with `sku`, `model_version` and
  `version_upgrade_option`. The status above is still proposed: whether to
  accept this ADR needs a maintainer decision.
- The shipped example configs stay unlimited, so existing smoke and
  benchmark runs are unaffected.
