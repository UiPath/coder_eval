.PHONY: help sync format check typecheck lint quick test test-live test-docker test-windows test-windows-smoke test-proxy test-smoke check-action-run validate-plugin test-mutate verify verify-noextra evalboard-verify docker-image docker-runtime delegate-sdk generate docs set-version audit clean-scratch test-cov coverage

help:  ## Show this help message
	@echo "Available commands:"
	@grep -E '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

PYTEST_WORKERS ?= 4
LIVE_MODEL := claude-haiku-5-5
SYNC_EXTRAS := --extra dev --extra all --extra harbor
VERSION = $(shell uv run python -c "import importlib.metadata as m; print(m.version('coder-eval'))")

sync:  ## Install every workspace package with every extra the gate needs (ADR 0002)
	uv sync --all-packages $(UV_SYNC_FLAGS) $(SYNC_EXTRAS)

format:  ## Auto-format code with ruff
	uv run ruff format .

check:  ## Check formatting, run ruff lint checks and the layer contract
	uv run ruff format --check .
	uv run ruff check .
	uv run lint-imports

typecheck:  ## Run pyright over src/coder_eval, src/coder_eval_adapter, harnesses, vendors, tools and tests/live, for Linux and for Windows (ADR 0020#documents-name-pyright-scope)
	uv run pyright
	uv run pyright --pythonplatform Windows

generate:  ## Regenerate the record JSON Schema, the reference docs, the harness parity table, the plugin's criteria reference and the docs indexes (R09)
	uv run python -m tools.generate.generate
	uv run python -m tools.generate.parity_doc
	uv run python -m tools.generate.doc_indexes

set-version:  ## Set one version in every versioned file and pin, re-lock, and regenerate: make set-version V=<version> (ADR 0002#nine-distributions-pinned-both)
	uv run python -m tools.set_version $(V)
	$(MAKE) sync
	$(MAKE) generate

docs:  ## Build the docs site with mkdocs --strict (into tmp/site)
	uv run mkdocs build --strict -d tmp/site

lint:  ## Run the lint ladder tests (every lint-marked test) and the size budget
	uv run pytest -m lint -n $(PYTEST_WORKERS) -v --tb=short -p no:warnings

QUICK_CHANGED = $(shell { git diff --name-only HEAD; git ls-files --others --exclude-standard; } 2>/dev/null)

quick:  ## Inner loop: check, lint and the unit tests of the paths the uncommitted change touches (ADR 0020)
	$(MAKE) check lint
	@paths="$$(uv run python -m tools.changed_tests $(QUICK_CHANGED))"; \
	if [ -z "$$paths" ]; then echo "quick: no unit tests map to the change"; \
	else uv run pytest $$paths -n $(PYTEST_WORKERS) -m "$(UNIT_MARKER)"; fi

TEST_FLAGS ?=
TEST_SHARD ?=
SHARD_FLAG = $(if $(TEST_SHARD),--shard $(TEST_SHARD))
COVERAGE_PARTS ?= tmp/coverage
test:  ## Run the unit suite on PYTEST_WORKERS workers, default 4 (excludes live, docker and lint tests); TEST_SHARD=I/N (0-based) runs one shard
	uv run pytest -n $(PYTEST_WORKERS) -m "$(UNIT_MARKER)" $(SHARD_FLAG) $(TEST_FLAGS)

test-cov:  ## Run the unit suite, or shard TEST_SHARD=I/N of it, and keep its coverage data in tmp/coverage (ADR 0020#ci-gate-runs-parallel)
	@mkdir -p $(COVERAGE_PARTS)
	COVERAGE_FILE=$(COVERAGE_PARTS)/part-$(subst /,-of-,$(TEST_SHARD)) $(MAKE) test TEST_FLAGS="--cov --cov-report= --durations=30"

coverage:  ## Combine the coverage data of test-cov, hold the coverage floor and write coverage.xml
	uv run coverage combine $(COVERAGE_PARTS)/part-*
	uv run coverage report --fail-under=80
	uv run coverage xml

LIVE_GROUP ?=

test-live:  ## Run live tests (real APIs and CLIs; needs the keys in .env); LIVE_GROUP=<group> runs one CI job's group (ADR 0020#live-jobs-run-per-group)
	LIVE_GROUP=$(LIVE_GROUP) uv run pytest -m live tests/ -v -n 0 -p no:cacheprovider --junit-xml=tmp/live/$(or $(LIVE_GROUP),all).xml

UNIT_MARKER := not live and not docker and not lint
DOCKER_MARKER := docker and not live

# `tasks/*.yaml` does not recurse, so every subdirectory holding a smoke-tagged task is listed;
# tests/test_makefile_smoke.py fails when a tagged task falls outside these globs.
SMOKE_GLOBS := tasks/*.yaml tasks/anti_cheat_reference/*.yaml

SMOKE_MODEL ?= $(LIVE_MODEL)
SMOKE_OUT := tmp/smoke
SMOKE_FLAGS = --model $(SMOKE_MODEL)
WINDOWS_SMOKE_OUT := tmp/windows-smoke

validate-plugin:  ## Validate the Claude Code plugin and marketplace manifests (needs the claude CLI)
	claude plugin validate ./plugins/coder-eval --strict
	claude plugin validate . --strict

check-action-run:  ## Check the outputs of a composite action run: make check-action-run WORKDIR=tasks RUN_DIR=... JUNIT=... RUN_MD=... CODER_EVAL=... (ADR 0020#action-dogfood-agentless)
	uv run --extra dev python -m tools.check_action_run --workdir "$(WORKDIR)" --run-dir "$(RUN_DIR)" --junit "$(JUNIT)" --run-md "$(RUN_MD)" --coder-eval "$(CODER_EVAL)"

test-smoke:  ## Run the e2e smoke buckets on a real model (Haiku; needs the Claude credential and make docker-image)
	rm -rf $(SMOKE_OUT)
	docker build -t byod-custom-image:0.1.0 templates/byod_smoke_test/
	uv run coder-eval run $(SMOKE_GLOBS) --tags smoke-pass $(SMOKE_FLAGS) --run-dir $(SMOKE_OUT)/pass
	uv run python -m tools.decompose_run $$(find $(SMOKE_OUT)/pass -name task.json) --max-residual-pct 5
	uv run coder-eval evaluate tasks/hello_date.yaml $(SMOKE_OUT)/pass/default/hello_date_smoke_test/00/artifacts --run-dir $(SMOKE_OUT)/evaluate
	@echo "--- now running smoke-fail bucket (expected to exit 1 with every row failed) ---"
	uv run coder-eval run $(SMOKE_GLOBS) --tags smoke-fail $(SMOKE_FLAGS) --run-dir $(SMOKE_OUT)/fail; test $$? -eq 1
	uv run python -m tools.check_smoke_fail $(SMOKE_OUT)/fail
	uv run coder-eval run $(SMOKE_GLOBS) --tags smoke-variants --experiment experiments/smoke_variants.yaml $(SMOKE_FLAGS) --run-dir $(SMOKE_OUT)/variants

DOCKER_WORKERS ?= 0
test-docker:  ## Run docker-marked tests on DOCKER_WORKERS workers, default 0 (needs a docker daemon; never spends on a model); TEST_SHARD=I/N (0-based) runs one shard
	uv run pytest -m "$(DOCKER_MARKER)" tests/ -v -n $(DOCKER_WORKERS) $(SHARD_FLAG)

test-windows: test  ## The Windows job's checks: the `make test` suite, `coder-eval --help` and the agentless smoke (ADR 0027#windows-job-runs-passing)
	uv run coder-eval --help
	rm -rf $(WINDOWS_SMOKE_OUT)/agentless
	uv run coder-eval run tasks/agentless_smoke_test.yaml --run-dir $(WINDOWS_SMOKE_OUT)/agentless

test-windows-smoke:  ## hello_date with Claude through Bedrock on this host (the windows-smoke job; needs the Bedrock credential and claude.exe on PATH)
	rm -rf $(WINDOWS_SMOKE_OUT)/hello_date
	uv run coder-eval run tasks/hello_date.yaml $(SMOKE_FLAGS) --run-dir $(WINDOWS_SMOKE_OUT)/hello_date

test-mutate:  ## Opt-in and slow: mutate kernel/ and report which mutants survive
	@mkdir -p mutants
	@ln -sfn ../fixtures mutants/fixtures
	@ln -sfn ../tasks mutants/tasks
	@ln -sfn ../experiments mutants/experiments
	uv run mutmut run "coder_eval.kernel.*"
	uv run mutmut results

PROXY_PROJECT := tools/litellm_proxy
PROXY_REQUIREMENTS := tmp/litellm-proxy-requirements.txt

test-proxy:  ## The LiteLLM proxy callback's tests under the proxy's own lock (tools/litellm_proxy/uv.lock); needs the network
	@mkdir -p tmp
	uv export --quiet --frozen --project $(PROXY_PROJECT) --no-emit-project -o $(PROXY_REQUIREMENTS)
	uv run --extra dev --with-requirements $(PROXY_REQUIREMENTS) pytest tests/unit/tools/test_cost_logger.py -q -n 0 -p no:cacheprovider

evalboard-verify:  ## Run the evalboard (Next.js dashboard) checks: tsc + vitest + next build
	# The JS half of the repo. Not folded into `make verify` because it needs a
	# Node/pnpm toolchain a Python-only contributor may not have — but it IS
	# gated in CI by the `evalboard` job, so a red run here is a red PR.
	cd evalboard && pnpm install --frozen-lockfile && pnpm verify

NOEXTRA_VENV := .venv-noextra

# Not $(SYNC_EXTRAS): this target must install less than the gate (ADR 0002).
verify-noextra:  ## Prove the harness extras and [uipath] are optional: a venv without one refuses the task that needs it at plan (ADR 0002#extra-optional-task-needs)
	rm -rf $(NOEXTRA_VENV)
	UV_PROJECT_ENVIRONMENT=$(NOEXTRA_VENV) uv sync --extra dev
	for package in coder_eval_codex coder_eval_antigravity coder_eval_opencode coder_eval_pi coder_eval_grok coder_eval_freehand coder_eval_uipath; do \
	  if $(NOEXTRA_VENV)/bin/python -c "import $$package" 2>/dev/null; then echo "$$package is in the base venv"; exit 1; fi; \
	done
	$(NOEXTRA_VENV)/bin/python -m pytest tests/unit/harness/test_registry.py::TestTotality::test_a_kind_behind_its_extra_is_refused_without_it -q -n 0 -p no:cacheprovider -o empty_parameter_set_mark=fail_at_collect
	UV_PROJECT_ENVIRONMENT=$(NOEXTRA_VENV) uv sync --extra dev --extra all
	$(NOEXTRA_VENV)/bin/python -m pytest tests/unit/harness/test_registry.py::TestTotality::test_the_built_in_kinds_are_the_known_set -q -n 0 -p no:cacheprovider
	UV_PROJECT_ENVIRONMENT=$(NOEXTRA_VENV) uv sync --extra dev --extra all --no-install-package coder-eval-uipath
	! $(NOEXTRA_VENV)/bin/python -c "import coder_eval_uipath"
	$(NOEXTRA_VENV)/bin/python -m pytest tests/unit/grading/test_registry.py::test_uipath_eval_is_refused_without_the_extra tests/unit/harness/test_registry.py::TestTotality::test_delegate_is_not_registered_without_the_extra tests/unit/resolve/test_checks.py -q -n 0 -p no:cacheprovider
	rm -rf $(NOEXTRA_VENV)

DOCKER_PLATFORM ?=
INSTALL_GROK ?=
docker-image:  ## Build the framework image coder-eval-agent:<version> (and :latest); DOCKER_PLATFORM=linux/amd64 for Delegate on Apple silicon; INSTALL_GROK=1 adds the pinned grok
	docker build $(if $(DOCKER_PLATFORM),--platform $(DOCKER_PLATFORM)) $(if $(filter 1,$(INSTALL_GROK)),--build-arg INSTALL_GROK=1) -t coder-eval-agent:$(VERSION) -t coder-eval-agent:latest -f docker/Dockerfile docker/

DELEGATE_SDK_DIR ?= tmp/delegate-sdk
DELEGATE_SDK_NPM_FLAGS ?=
DELEGATE_SDK_VERSION = $(shell uv run python -c 'from coder_eval_uipath.delegate.contract import MINIMUM_SDK_VERSION; print(MINIMUM_SDK_VERSION)')
delegate-sdk:  ## Install the Delegate SDK release that the contract names into DELEGATE_SDK_DIR (public npmjs, no token); for docker on macOS add DELEGATE_SDK_NPM_FLAGS="--os=linux --cpu=x64 --libc=glibc" and a separate DELEGATE_SDK_DIR
	npm install --prefix $(DELEGATE_SDK_DIR) $(DELEGATE_SDK_NPM_FLAGS) --@uipath:registry=https://registry.npmjs.org/ "@uipath/delegate-sdk@$(or $(DELEGATE_SDK_VERSION),$(error the contract names no Delegate SDK version))"

docker-runtime:  ## Build the relocatable kit coder-eval-runtime:<version> (a COPY --from source)
	docker build -t coder-eval-runtime:$(VERSION) -t coder-eval-runtime:latest -f docker/Dockerfile.runtime docker/

AUDIT_IGNORES = $(shell uv run python -c 'import tomllib; print(" ".join("--ignore-vuln " + v["id"] for v in tomllib.load(open("osv-scanner.toml", "rb")).get("IgnoredVulns", [])))')

audit:  ## Scan both locks, the project's and the LiteLLM proxy's (pip-audit), and the shipped code (bandit); needs the network (ADR 0020#make-audit-stays-out)
	@mkdir -p tmp
	uv export --quiet --frozen --all-packages --no-emit-workspace $(SYNC_EXTRAS) -o tmp/audit-requirements.txt
	uv run pip-audit -r tmp/audit-requirements.txt --disable-pip --desc off $(AUDIT_IGNORES)
	uv export --quiet --frozen --project $(PROXY_PROJECT) --no-emit-project -o tmp/audit-proxy-requirements.txt
	uv run pip-audit -r tmp/audit-proxy-requirements.txt --disable-pip --desc off $(AUDIT_IGNORES)
	uv run bandit -r src/ harnesses/ vendors/ tools/litellm_proxy/ -ll -q -x '*/tests/*'

clean-scratch:  ## Remove tmp/ entries older than 7 days (tmp/hermetic is kept) and mutants/
	@if [ -d tmp ]; then find tmp -mindepth 1 -maxdepth 1 -mtime +7 ! -name hermetic -exec rm -rf {} +; fi
	rm -rf mutants

verify: check typecheck lint  ## Run all verification steps (CI equivalent)
	rm -rf $(COVERAGE_PARTS)
	$(MAKE) test-cov
	$(MAKE) coverage

.DEFAULT_GOAL := help
