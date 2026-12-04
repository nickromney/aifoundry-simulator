---
name: verify-aifoundry-simulator
description: Bring up an isolated AI Foundry simulator container (compose project aifoundry-simulator-verify, loopback-only on 127.0.0.1:8120), send recorded chat/embedding/content-safety requests, run the repo's smoke scripts and the foundrysim CLI. Use when you need to prove a wire-shape, semantic-cache, content-safety or management change against the running container.
---

# Verify the AI Foundry simulator

```bash
make verify            # launch, doctor, cache miss/hit, stats, smoke, cleanup; ends with VERIFY PASS
make verify-dry-run    # print the plan, change nothing
```

For single steps, drive `scripts/control.sh` (`--help` lists commands and
environment; nothing runs without `--execute`):

```bash
C() { /bin/bash skills/verify-aifoundry-simulator/scripts/control.sh --execute "$@"; }
P='/openai/deployments/gpt-demo/chat/completions?api-version=2024-10-21'
K='api-key: local-foundry-key-alpha'
C launch          # VERIFY_PORT=8121 C launch if 8120 is taken
C doctor
C cli cache-flush
C request POST "$P" "$K" --json '{"messages":[{"role":"user","content":"What is the capital of France?"}]}'   # x-semantic-cache: miss
C request POST "$P" "$K" --json '{"messages":[{"role":"user","content":"what is the capital of france"}]}'   # hit
C cli cache-stats
C smoke
C cleanup         # if it fails: VERIFY_RUN_ID=<run-id> C cleanup
```

Evidence lands in `.run/verify/<run>/evidence/` (git-ignored). `request`
records any HTTP status, so read `status.txt`; `cli` and `smoke` exit with the
underlying status.

## Proof standards

- Cache claims need the miss/hit header pair and `cache-stats` counters that
  agree.
- Safety claims need a request that should be blocked (400 `content_filter`)
  and one that should pass.
- Report timings with the simulated latency (400 ms on `gpt-demo`) named.
- Name `examples/apim-integration` as skipped: it needs the sibling
  apim-simulator.

## Gotchas

- Use `C smoke`, not `make smoke`: `make smoke` targets the user's stack on
  port 8020.
- `cache-flush` clears entries but not the hit and miss counters; relaunch for
  clean numbers.
- `scripts/verify-lib.sh`, `tests/contract.bats` and `verify.mk` are vendored
  from verify-kit (pinned by `verify-kit.lock`, checked by `make verify-test`).
  Edit only `scripts/control.sh` and `tests/aifoundry-simulator.bats`.
