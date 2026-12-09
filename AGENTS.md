# Repository Guidelines

- `make local-ci` is the gate: lint, tests, Compose config, provider and verify-skill checks. Claims about the running container need host-port smoke (`make smoke`) or `make verify`.
- The gate holds the Terraform provider's schema (fields, required, defaults, nulls) to `contracts/management_resources.json`, which a test derives from the app; `make provider-contract` rewrites it. It does not apply a plan: after changing management resources or the provider, run `make provider-testacc`.
