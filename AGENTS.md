# Repository Guidelines

- `make local-ci` is the gate: lint, tests, Compose config, provider and verify-skill checks. Claims about the running container need host-port smoke (`make smoke`) or `make verify`.
- The gate holds the Terraform provider's schema (fields, required, defaults, nulls) to `contracts/management_resources.json`, which a test derives from the app; `make provider-contract` rewrites it. It does not apply a plan: after changing management resources or the provider, run `make provider-testacc`.
- `make mutation-gate` holds `app.tools`, `app.rate_limits`, `app.response_store` and `app.request_log` at zero surviving mutants; it takes several minutes and is not part of `local-ci`. Run it after changing one of those modules or their tests. To add a module, score it with `make mutation MODULE=app.<name>`, kill or remove what survives, then add it to `DEFAULT_MODULES` in `scripts/mutation_test.py`.
