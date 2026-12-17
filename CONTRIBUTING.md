# Contributing

This repo follows the same delivery discipline as the sibling
[apim-simulator](https://github.com/nickromney/apim-simulator).

## Setup

```bash
uv sync --extra dev
make hooks          # lefthook pre-commit (staged lint) + pre-push (local-ci)
```

## Before opening a PR

```bash
make local-ci       # gitleaks, lint, test, test-console, compose-config, provider-check, verify-test
```

The gate needs uv, Docker, gitleaks, Go, shellcheck and bats, and names any
that is missing. `make prereqs` checks for them all at once. The console's
browser tests also need Chromium: run `make test-console-browser` once, and
again when the Playwright version in the `Makefile` changes. After changing
management resources or the Terraform provider, also run
`make provider-testacc`: the gate checks the provider's schema against
`contracts/management_resources.json` (`make provider-contract` rewrites it
from the app) but never applies a plan.

There is no push-triggered CI; the pre-push hook runs the same gate
locally. Skip it only with a reason (`LEFTHOOK=0 git push`).

## Ground rules

- **Honest labels.** Any behaviour that simulates rather than mirrors Azure
  is labelled `adapted` in [contracts/contract_matrix.yml](contracts/contract_matrix.yml)
  and explained in [docs/SCOPE.md](docs/SCOPE.md). New surfaces need a
  matrix entry with an owning test: `tests/test_contract_matrix.py` keeps
  ids and tests in step, and the route gate in `tests/conftest.py` fails a
  full run if any route gets no non-error answer from a contract-marked
  test. The gate does not check which id that test carries; that is for
  review.
- **Config is the source of truth.** Management writes are process-local
  and must leave a state a config file could produce
  ([ADR 0002](docs/adr/0002-runtime-writable-management-resources.md)); the
  CLI stays a thin HTTP client with no private back doors.
- **No offensive content.** Content-safety behaviour is exercised through
  simulation triggers and the mild demo lexicons; keep it that way.
- **Coverage gate.** `make test` enforces 75% branch coverage; keep new
  code tested at that bar or better.
