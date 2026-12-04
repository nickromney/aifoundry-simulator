# Repository Guidelines

Use this file for durable, concise guidance for coding agents in this repository.

## Foundry conventions

- `make local-ci` is the gate: lint, tests (coverage, contract, architecture and golden-output checks), Compose config, provider and verify-skill checks. Run `make provider-testacc` after changing management resources or the Terraform provider. Claims about the running container need host-port smoke (`make smoke`, `make -C examples/apim-integration smoke`) or `make verify` (`skills/verify-aifoundry-simulator/SKILL.md`).
- Label honestly: behaviour that simulates rather than mirrors Azure is `adapted` in `contracts/contract_matrix.yml` and explained in `docs/SCOPE.md`.
- The loaded state must always be one a config file could produce. Runtime writes are process-local; config changes need app recreation.
- A new step in a chat-kind request goes in `generate` (`app/generation.py`), not in a wire format. A request option that changes the answer must be part of the cache options key.
- `tests/test_gateway_pairing_contract.py` pins values the sibling apim-simulator's smoke depends on; changing an expected value there is a cross-repo change.
- Before optimizing, read `docs/FOUNDRY-PERFORMANCE.md`: profile first, one lever per change, and never regenerate the golden file to make a change pass.
- For system design, operational diagnosis, or control changes, read `docs/AGENT-OPERATING-MODEL.md`. Before changing APIM integration, runtime state, caching, or operator UI, read `docs/SIMULATOR-DESIGN.md`.

## Codex workflow

- Keep this file short, concrete, and repo-specific. Capture layout, commands, conventions, constraints, and done criteria; move repeatable procedures to scoped skills/docs.
- For each task, state the goal, relevant context/files, constraints, and verification criteria. Plan complex or ambiguous work before editing.
- Keep one thread per coherent outcome. Read only relevant files; delegate bounded exploration/tests when useful, and use worktrees for parallel work.
- Verify changes with focused tests and applicable lint, formatting, type checks, builds, and diff review; report checks run or skipped.
- Prefer least-privilege permissions and dry-runs. Add MCP/tools only when they remove a real repeated loop.
- Use background or scheduled work for long-running or recurring tasks instead of continuous polling.
- After a repeated mistake or correction, update this file with the smallest actionable rule that would prevent it.

Reference: https://learn.chatgpt.com/guides/best-practices
