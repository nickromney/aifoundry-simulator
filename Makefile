.DEFAULT_GOAL := help

COMPOSE ?= docker compose
UV_RUN ?= uv run

FOUNDRY_PORT ?= 8020
FOUNDRY_BASE_URL ?= http://127.0.0.1:$(FOUNDRY_PORT)
SMOKE_FOUNDRY_BASE_URL ?= $(FOUNDRY_BASE_URL)

export FOUNDRY_PORT SMOKE_FOUNDRY_BASE_URL

HELP_FMT := "  %-24s %s\n"

BENCHMARK_SCENARIO ?= embeddings
BENCHMARK_REQUESTS ?= 1000
BENCHMARK_ENTRIES ?= 128

.PHONY: help prereqs hooks build up up-keyless down restart logs smoke smoke-foundry smoke-cache smoke-safety test fmt lint lint-check lint-yaml compose-config local-ci provider-check provider-testacc

help:
	@printf "Run:\n"
	@printf "\nStack lifecycle:\n"
	@printf $(HELP_FMT) "up" "Build and start the simulator on localhost:$(FOUNDRY_PORT)"
	@printf $(HELP_FMT) "up-keyless" "Start with examples/foundry.keyless.json (trusts apim-simulator managed identity tokens)"
	@printf $(HELP_FMT) "down" "Stop the simulator stack"
	@printf $(HELP_FMT) "restart" "Recreate the simulator container"
	@printf $(HELP_FMT) "logs" "Follow simulator logs"
	@printf $(HELP_FMT) "build" "Build the container image"
	@printf "\nSmoke tests (need a running stack):\n"
	@printf $(HELP_FMT) "smoke" "Run all direct Foundry smoke tests"
	@printf $(HELP_FMT) "smoke-foundry" "Core surfaces: chat, embeddings, v1, auth, management"
	@printf $(HELP_FMT) "smoke-cache" "Semantic cache: miss/hit, threshold, streaming replay"
	@printf $(HELP_FMT) "smoke-safety" "Content safety and Language PII: analyze, shield, blocklists, filtering, redaction"
	@printf "\nDevelopment:\n"
	@printf $(HELP_FMT) "test" "Run pytest with branch coverage"
	@printf $(HELP_FMT) "fmt" "Format Python with ruff"
	@printf $(HELP_FMT) "lint" "Run every lint gate"
	@printf $(HELP_FMT) "lint-check" "ruff format --check, ruff check and ty check"
	@printf $(HELP_FMT) "lint-yaml" "yamllint over the repo"
	@printf $(HELP_FMT) "compose-config" "Validate the compose file"
	@printf $(HELP_FMT) "local-ci" "gitleaks, lint, test, compose-config, provider-check, verify-test (pre-push gate)"
	@printf $(HELP_FMT) "hooks" "Install lefthook git hooks"
	@printf $(HELP_FMT) "prereqs" "Check Docker and uv are ready (local-ci also needs gitleaks, Go, shellcheck and bats)"
	@printf $(HELP_FMT) "benchmark" "Measure CPU work (BENCHMARK_SCENARIO=embeddings|cache-hit|cache-miss)"
	@printf $(HELP_FMT) "profile" "Write a CPU profile to .run/foundry.prof"
	@printf $(HELP_FMT) "golden-check" "Verify deterministic embeddings/cache behavior against saved outputs"
	@printf "\nTerraform provider (terraform-provider-foundrysim, needs Go):\n"
	@printf $(HELP_FMT) "provider-check" "gofmt, go vet and unit tests"
	@printf $(HELP_FMT) "provider-testacc" "Acceptance tests with terraform against a throwaway simulator"
	@printf "\nAPIM + Foundry pairing:\n"
	@printf $(HELP_FMT) "pairing-up" "Start the APIM gateway on localhost:8030 (run make up first)"
	@printf $(HELP_FMT) "pairing-smoke" "Check APIM forwarding: auth, cache miss/hit, content safety, PII, streaming, embeddings, Responses"
	@printf $(HELP_FMT) "" "Needs Foundry and the pairing gateway running; clears Foundry's semantic cache"
	@printf $(HELP_FMT) "pairing-down" "Stop the pairing gateway before stopping Foundry"
	@printf "\nVerification skill (skills/verify-aifoundry-simulator):\n"
	@printf $(HELP_FMT) "verify" "Prove the container end to end: launch, cache miss/hit, stats, smoke, cleanup"
	@printf $(HELP_FMT) "verify-dry-run" "Show what make verify would do, without doing it"
	@printf $(HELP_FMT) "verify-test" "Run the verification harness's BATS contract tests under Bash 3.2"

prereqs:
	@command -v docker >/dev/null 2>&1 || { echo "docker is required"; exit 1; }
	@docker info >/dev/null 2>&1 || { echo "Docker daemon is not running"; exit 1; }
	@command -v uv >/dev/null 2>&1 || { echo "uv is required for tests and smoke scripts"; exit 1; }
	@echo "prereqs OK"

hooks:
	lefthook install

build:
	$(COMPOSE) build

up:
	$(COMPOSE) up --build --detach --wait
	@echo "aifoundry-simulator ready on $(FOUNDRY_BASE_URL)"
	@echo "try: curl $(FOUNDRY_BASE_URL)/foundry/health"

up-keyless:
	@AIFOUNDRY_CONFIG_PATH=/app/examples/foundry.keyless.json $(MAKE) --no-print-directory up

down:
	$(COMPOSE) down --remove-orphans

restart:
	$(COMPOSE) up --detach --force-recreate

logs:
	$(COMPOSE) logs --follow aifoundry-simulator

smoke: smoke-foundry smoke-cache smoke-safety

smoke-foundry:
	$(UV_RUN) python scripts/smoke_foundry.py

smoke-cache:
	$(UV_RUN) python scripts/smoke_semantic_cache.py

smoke-safety:
	$(UV_RUN) python scripts/smoke_content_safety.py

test:
	$(UV_RUN) --extra dev pytest -q --cov=app --cov-branch --cov-report=term-missing --cov-report=xml
	mkdir -p coverage-reports
	cp coverage.xml coverage-reports/python-coverage-report.xml

fmt:
	$(UV_RUN) --extra dev ruff format .

lint: lint-check lint-yaml

lint-check:
	$(UV_RUN) --extra dev ruff format --check .
	$(UV_RUN) --extra dev ruff check .
	$(UV_RUN) --extra dev ty check app tests scripts

lint-yaml:
	$(UV_RUN) --extra dev yamllint .

compose-config:
	$(COMPOSE) config --quiet
	$(MAKE) -C examples/apim-integration config

local-ci:
	@for tool in uv docker gitleaks go gofmt shellcheck bats; do \
		command -v $$tool >/dev/null 2>&1 || { echo "$$tool is required for local CI"; exit 1; }; \
	done
	gitleaks detect --source . --config .gitleaks.toml --redact
	@$(MAKE) --no-print-directory lint
	@$(MAKE) --no-print-directory test
	@$(MAKE) --no-print-directory compose-config
	@$(MAKE) --no-print-directory provider-check
	@$(MAKE) --no-print-directory verify-test

.PHONY: benchmark profile golden-check
benchmark:
	$(UV_RUN) --extra dev python scripts/benchmark_foundry.py --scenario $(BENCHMARK_SCENARIO) --requests $(BENCHMARK_REQUESTS) --entries $(BENCHMARK_ENTRIES)

profile:
	mkdir -p .run
	$(UV_RUN) --extra dev python scripts/benchmark_foundry.py --scenario $(BENCHMARK_SCENARIO) --requests $(BENCHMARK_REQUESTS) --entries $(BENCHMARK_ENTRIES) --profile .run/foundry.prof

golden-check:
	mkdir -p .run
	$(UV_RUN) --extra dev python scripts/benchmark_foundry.py --golden > .run/foundry-golden.json
	cmp docs/performance/foundry-golden.json .run/foundry-golden.json
	shasum -a 256 -c docs/performance/golden_checksums.txt

.PHONY: pairing-up pairing-smoke pairing-down
pairing-up:
	$(MAKE) -C examples/apim-integration up

pairing-smoke:
	$(MAKE) -C examples/apim-integration smoke

pairing-down:
	$(MAKE) -C examples/apim-integration down

# Verification skill (skills/verify-aifoundry-simulator): isolated compose project on 127.0.0.1:8120.
# Targets come from verify-kit: verify, verify-dry-run, verify-test.
VERIFY_SKILL := skills/verify-aifoundry-simulator
include $(VERIFY_SKILL)/verify.mk

provider-check:
	$(MAKE) -C terraform-provider-foundrysim check

provider-testacc:
	$(MAKE) -C terraform-provider-foundrysim testacc
