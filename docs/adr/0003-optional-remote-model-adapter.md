# ADR 0003: Optional remote model adapter

- Status: Proposed. Nothing is implemented, planned or decided. This records a
  question so that a later decision starts from verified facts.
- Date: 2026-11-30

## Context

Facts about the current code, each checked against the repository:

- `app/engine.py` is the only engine. `completion_result` echoes the last user
  message into `Simulated completion from '<model>'. You asked: "<prompt>". ...`.
- `Deployment` in `app/config.py` has `name`, `model`, `kind`, `content_filter`,
  `semantic_cache`, `latency_ms` and `dimensions`. There is no upstream field.
- `httpx` is already a runtime dependency (`pyproject.toml`). `app/auth.py`
  uses it to fetch JWKS when keyless auth is configured, and `app/cli.py` uses it
  as a client. No code path calls a model.
- Streaming is a replay: `sse_chunks` in `app/engine.py` splits a finished
  completion payload into chunks. Nothing is generated incrementally.
- The semantic cache entry carries an options key built by `_cache_options` in
  `app/pipeline.py` from `max_tokens` and `stop` only.
- Token usage is estimated at about four characters per token (`estimate_tokens`),
  not counted by a tokenizer.
- [ADR 0001](0001-simulate-the-services-apim-defers-to.md) describes the
  container as demonstrating its features with zero cloud calls.
- The sibling's fragment smoke asserts the exact echo text and
  `system_fingerprint` (see
  [examples/apim-integration](../../examples/apim-integration/README.md)), and
  this repo pins them in `tests/test_gateway_pairing_contract.py`.
- [docs/MODEL-SERVING.md](../MODEL-SERVING.md) rejects `extra-parameters:
  pass-through` on Model Inference routes because the local engine has nothing to
  forward to.

The open question is whether people who want a real model behind the same
filters, cache and wire shapes should get one here, or elsewhere.

## Options

### A. Stay local-only (current behaviour)

Every deployment is the deterministic echo. No credentials, network or cost, and
every "adapted" label in [SCOPE.md](../SCOPE.md) stays true. A user who wants a
real model points their client at the real service or at another local server
and loses this simulator's filters and cache for it.

### B. Opt-in per-deployment OpenAI-compatible upstream

A deployment could name an upstream base URL and a credential reference. Only
those deployments call out; every other deployment stays an echo. Sketch, not a
design:

- one non-streaming upstream call through `httpx`; a streaming client still gets
  the existing replay of the finished payload;
- the existing prompt filter, output filter, blocklists and semantic cache apply
  around the call, unchanged;
- the contract matrix gets a separate label, for example `remote`, because
  "adapted = deterministic simulation" would be false for these deployments;
- off by default, so the zero-cloud-calls statement holds unless a config opts in.

## Consequences if B were adopted

- Determinism is lost for those deployments: tests and the gateway pairing must
  keep using an echo deployment such as `gpt-nofilter`.
- The cache key (`max_tokens`, `stop`) would no longer cover everything that
  changes a real answer, such as temperature, seed or the model behind the URL.
  A hit could return a wrong answer. The key would need review first.
- Token usage could come from the upstream response instead of the estimate;
  streamed usage would still be a replay.
- A credential for a paid service would sit in a config file or environment of a
  tool whose docs say demo keys only. ADR 0001's statement would need an
  amendment, and [SECURITY.md](../../SECURITY.md) a review.
- Upstream errors, timeouts and rate limits need a mapping to this repo's error
  envelopes, plus a decision about whether a failure is cached or counted.
- `extra-parameters: pass-through` would become meaningful for those
  deployments only, which is a separate decision from this one.
- It widens the scope toward being a proxy for real services.

## Open questions

- Is there a concrete user need that a gateway in front of a real model, with
  this repo only handling Content Safety and PII, does not already meet?
- Which upstream shapes would count: OpenAI v1 only, or Azure OpenAI too?
- Should the credential be an environment variable name rather than a value in
  the config file?
- Should this be a separate image or profile so the default build carries no
  such code path?

## Decision

None. Status stays Proposed until someone accepts, amends or withdraws it.
