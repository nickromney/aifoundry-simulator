.DEFAULT_GOAL := help

COMPOSE ?= docker compose
UV_RUN ?= uv run
# Not a project dependency: only the console's browser tests and the screenshots use it.
PLAYWRIGHT ?= playwright==1.66.1

FOUNDRY_PORT ?= 8020
FOUNDRY_BASE_URL ?= http://127.0.0.1:$(FOUNDRY_PORT)
SMOKE_FOUNDRY_BASE_URL ?= $(FOUNDRY_BASE_URL)
# Its own project directory, so the root .env has to be named.
JOURNEY_COMPOSE ?= $(COMPOSE) $(if $(wildcard .env),--env-file .env) -f examples/journey/compose.yml

export FOUNDRY_PORT SMOKE_FOUNDRY_BASE_URL

BENCHMARK_SCENARIO ?= embeddings
BENCHMARK_REQUESTS ?= 1000
BENCHMARK_ENTRIES ?= 128
BENCHMARK_PAIRS ?= 9
BENCHMARK_ONLY ?=

# benchmark-compare and oracle-compare set the working tree against the app and example config of this commit.
BASE_REF ?= main
PERF_DIR := .run/perf
ARCHIVE_BASE = rm -rf $(PERF_DIR)/base && mkdir -p $(PERF_DIR)/base && git archive $(BASE_REF) app examples | tar -x -C $(PERF_DIR)/base

# `make help` is generated from the ## comments, under the ##@ headings. Keep targets
# sorted within each heading, and the verification skill last: its targets are in the include.
.PHONY: benchmark benchmark-compare build compose-config conformance diagrams down fmt fuzz golden-check help hooks journey journey-down lint lint-check lint-shell lint-yaml local-ci logs mutation mutation-clean mutation-gate mutation-show oracle-compare pairing-down pairing-smoke pairing-up prereqs profile provider-check provider-contract provider-testacc replay restart scan screenshots smoke smoke-cache smoke-foundry smoke-safety test test-console test-console-browser up up-keyless

##@ Stack lifecycle

build: ## Build the container image
	$(COMPOSE) build

down: ## Stop the simulator stack
	$(COMPOSE) down --remove-orphans

journey: ## Run an example app against its own simulator on port 8040 (docs/JOURNEY.md)
	$(JOURNEY_COMPOSE) run --build --rm app

journey-down: ## Stop the simulator that make journey left running
	$(JOURNEY_COMPOSE) down --remove-orphans

logs: ## Follow simulator logs
	$(COMPOSE) logs --follow aifoundry-simulator

restart: ## Recreate the simulator container
	$(COMPOSE) up --detach --force-recreate

scan: ## Build the image and scan it with Trivy; fails on a fixable HIGH or CRITICAL finding
	$(COMPOSE) build --pull
	./scripts/scan_image.sh aifoundry-simulator:latest

up: ## Build and start the simulator on FOUNDRY_PORT (default 8020)
	$(COMPOSE) up --build --detach --wait
	@echo "aifoundry-simulator ready on $(FOUNDRY_BASE_URL)"
	@echo "try: curl $(FOUNDRY_BASE_URL)/foundry/health"

up-keyless: ## Start with examples/foundry.keyless.json (trusts apim-simulator managed identity tokens)
	@AIFOUNDRY_CONFIG_PATH=/app/examples/foundry.keyless.json $(MAKE) --no-print-directory up

##@ Smoke tests (need a running stack)

smoke: smoke-foundry smoke-cache smoke-safety ## Run all direct Foundry smoke tests

smoke-cache: ## Semantic cache: miss/hit, threshold, streaming replay
	$(UV_RUN) python scripts/smoke_semantic_cache.py

smoke-foundry: ## Core surfaces: chat, embeddings, v1, auth, management
	$(UV_RUN) python scripts/smoke_foundry.py

smoke-safety: ## Content safety and Language PII: analyze, shield, blocklists, filtering, redaction
	$(UV_RUN) python scripts/smoke_content_safety.py

##@ Development

benchmark: ## Measure CPU work (BENCHMARK_SCENARIO=embeddings|cache-hit|cache-miss)
	$(UV_RUN) --extra dev python scripts/benchmark_foundry.py --scenario $(BENCHMARK_SCENARIO) --requests $(BENCHMARK_REQUESTS) --entries $(BENCHMARK_ENTRIES)

benchmark-compare: ## Time each kind of request here and at BASE_REF (default main), in pairs of fresh processes
	$(ARCHIVE_BASE)
	$(UV_RUN) --extra dev python scripts/benchmark_compare.py --base $(PERF_DIR)/base --cand . --pairs $(BENCHMARK_PAIRS) --keep $(PERF_DIR)/compare $(if $(BENCHMARK_ONLY),--only $(BENCHMARK_ONLY))

compose-config: ## Validate the compose files
	$(COMPOSE) config --quiet
	$(JOURNEY_COMPOSE) config --quiet
	$(MAKE) -C examples/apim-integration config

conformance: ## Hold the simulator to Microsoft's published contracts and rewrite CONFORMANCE.md
	$(UV_RUN) --extra dev python -m scripts.conformance

diagrams: ## Draw the README diagram (needs D2)
	@set -e; for theme in light dark; do \
	  d2 --layout elk --pad 10 diagrams/$$theme.d2 diagrams/$$theme.svg; \
	done

fmt: ## Format Python with ruff
	$(UV_RUN) --extra dev ruff format .

fuzz: ## Random requests and schemas, 5,000 new ones per check (the gate runs the same 150 each time)
	HYPOTHESIS_PROFILE=long $(UV_RUN) --extra dev pytest -q tests/test_fuzz.py tests/test_schema_oracle.py

golden-check: ## Verify deterministic embeddings/cache behaviour against saved outputs
	mkdir -p .run
	$(UV_RUN) --extra dev python scripts/benchmark_foundry.py --golden > .run/foundry-golden.json
	cmp docs/performance/foundry-golden.json .run/foundry-golden.json
	shasum -a 256 -c docs/performance/golden_checksums.txt

help: ## Show this help
	@echo 'New here? Run make prereqs, then make up, then make smoke.'
	@awk -F ':.*## ' '/^##@ / { printf "\n%s:\n", substr($$0, 5) } \
	  /^[a-z0-9-]+:.*## / { printf "  %-18s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

hooks: ## Install lefthook git hooks
	lefthook install

lint: lint-check lint-shell lint-yaml ## Run every lint gate

lint-check: ## uv.lock is current, ruff format --check, ruff check and ty check
	uv lock --check
	$(UV_RUN) --extra dev ruff format --check .
	$(UV_RUN) --extra dev ruff check .
	$(UV_RUN) --extra dev ty check app tests scripts

lint-shell: ## shellcheck over scripts/
	shellcheck scripts/*.sh

lint-yaml: ## yamllint over the repo
	$(UV_RUN) --extra dev yamllint .

local-ci: ## gitleaks, lint, test, test-console, compose-config, provider-check, verify-test (pre-push gate)
	@for tool in uv docker gitleaks go gofmt shellcheck bats; do \
		command -v $$tool >/dev/null 2>&1 || { echo "$$tool is required for local CI"; exit 1; }; \
	done
	gitleaks detect --source . --config .gitleaks.toml --redact
	@$(MAKE) --no-print-directory lint
	@$(MAKE) --no-print-directory test
	@$(MAKE) --no-print-directory test-console
	@$(MAKE) --no-print-directory compose-config
	@$(MAKE) --no-print-directory provider-check
	@$(MAKE) --no-print-directory verify-test

mutation: ## Mutation-test one module (MODULE=app.tools)
	@[ -n "$(MODULE)" ] || { echo "MODULE is required, e.g. make mutation MODULE=app.tools"; exit 1; }
	$(UV_RUN) --extra dev --extra mutation python scripts/mutation_test.py --module $(MODULE) --no-fail

mutation-clean: ## Delete mutation-testing output
	rm -rf mutants .run/mutation

mutation-gate: ## Mutation-test the curated modules; fail if a mutant survives
	$(UV_RUN) --extra dev --extra mutation python scripts/mutation_test.py

mutation-show: ## Show one mutant (MUTANT=app.tools.x_served_tier__mutmut_1)
	@[ -n "$(MUTANT)" ] || { echo "MUTANT is required, e.g. make mutation-show MUTANT=app.tools.x_served_tier__mutmut_1"; exit 1; }
	$(UV_RUN) --extra dev --extra mutation mutmut show $(MUTANT)

oracle-compare: ## Send the same fixed requests here and to BASE_REF (default main); fail if any answer differs
	$(ARCHIVE_BASE)
	$(UV_RUN) --extra dev python scripts/behaviour_oracle.py run --app-root $(PERF_DIR)/base --out $(PERF_DIR)/oracle-base.jsonl
	$(UV_RUN) --extra dev python scripts/behaviour_oracle.py run --app-root . --out $(PERF_DIR)/oracle-here.jsonl
	$(UV_RUN) --extra dev python scripts/behaviour_oracle.py diff $(PERF_DIR)/oracle-base.jsonl $(PERF_DIR)/oracle-here.jsonl

prereqs: ## Check that the tools you need are installed
	@./scripts/prereqs.sh

profile: ## Write a CPU profile to .run/foundry.prof
	mkdir -p .run
	$(UV_RUN) --extra dev python scripts/benchmark_foundry.py --scenario $(BENCHMARK_SCENARIO) --requests $(BENCHMARK_REQUESTS) --entries $(BENCHMARK_ENTRIES) --profile .run/foundry.prof

replay: build ## Send the recorded live requests to the built image and compare the answers
	./scripts/replay_container.sh aifoundry-simulator:latest

screenshots: build ## Retake docs/screenshots in light and dark against a throwaway simulator on port 8022
	@set -e; docker run --rm --detach --name foundry-screenshots --publish 127.0.0.1:8022:8000 aifoundry-simulator:latest >/dev/null; \
	trap 'docker rm --force foundry-screenshots >/dev/null' EXIT; \
	curl --silent --fail --output /dev/null --retry 20 --retry-all-errors --retry-delay 1 http://127.0.0.1:8022/foundry/health; \
	$(UV_RUN) --with $(PLAYWRIGHT) python scripts/screenshots.py

test: ## Run pytest with branch coverage
	$(UV_RUN) --extra dev pytest -q --cov=app --cov-branch --cov-report=term-missing --cov-report=xml
	mkdir -p coverage-reports
	cp coverage.xml coverage-reports/python-coverage-report.xml

test-console: ## Use the console in headless Chromium (once: make test-console-browser)
	$(UV_RUN) --extra dev --with $(PLAYWRIGHT) pytest -q tests/browser

test-console-browser: ## Download the Chromium that test-console and screenshots use
	$(UV_RUN) --with $(PLAYWRIGHT) playwright install chromium

##@ Terraform provider (terraform-provider-foundrysim, needs Go)

provider-check: ## gofmt, go vet and unit tests
	$(MAKE) -C terraform-provider-foundrysim check

provider-contract: ## Rewrite contracts/management_resources.json from the app (the gate checks both sides against it)
	UPDATE_PROVIDER_CONTRACT=1 $(UV_RUN) --extra dev pytest -q --no-cov tests/test_provider_contract.py

provider-testacc: ## Acceptance tests with terraform against a throwaway simulator
	$(MAKE) -C terraform-provider-foundrysim testacc

##@ APIM + Foundry pairing

pairing-down: ## Stop the pairing gateway before stopping Foundry
	$(MAKE) -C examples/apim-integration down

pairing-smoke: ## Check APIM forwarding (needs up and pairing-up; clears Foundry's semantic cache)
	$(MAKE) -C examples/apim-integration smoke

pairing-up: ## Start the APIM gateway on localhost:8030 (run make up first)
	$(MAKE) -C examples/apim-integration up

.DEFAULT:
	@echo "Unknown target '$@'. Run 'make help' to list them." >&2; exit 2

##@ Verification skill (skills/verify-aifoundry-simulator)

# Isolated compose project on 127.0.0.1:8120.
# Targets come from verify-kit: verify, verify-dry-run, verify-test.
VERIFY_SKILL := skills/verify-aifoundry-simulator
include $(VERIFY_SKILL)/verify.mk
