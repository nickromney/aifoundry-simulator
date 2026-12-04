# Repository Guidelines

- `make local-ci` is the gate: lint, tests, Compose config, provider and verify-skill checks. Claims about the running container need host-port smoke (`make smoke`) or `make verify`.
