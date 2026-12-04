# Repository Guidelines

- `make local-ci` is the gate: lint, tests, Compose config, provider and verify-skill checks. Claims about the running container need host-port smoke (`make smoke`) or `make verify`.
- After changing management resources or the Terraform provider, run `make provider-testacc`: the gate runs only the provider's unit tests, which never talk to the simulator.
