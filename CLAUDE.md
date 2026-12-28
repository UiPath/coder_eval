# CLAUDE.md

Working reference for AI assistants on `coder_eval`.

**Writing style:** write the prose of this repository (the docs, the ADRs, the docstrings and this
file) in ASD-STE-100.

A `CLAUDE.local.md` beside this file holds the rules of one checkout. Git ignores it, and in that
checkout its rules win over this file.

## What this is

coder-eval is a framework that evaluates AI coding agents and their skills. It runs an agent
on a task in a sandbox, grades the result with criteria, and writes records and reports.
`docs/design/architecture.md` describes the system.

## Build commands

If you run one command, run `make verify`. Set up with `make sync`. It installs every
extra that the gate needs (ADR 0002).

```bash
make format      # ruff format
make check       # ruff format --check, ruff check and the layer contract
make typecheck   # pyright over src/coder_eval, src/coder_eval_adapter, harnesses, vendors, tools and tests/live, for Linux and for Windows (ADR 0020#documents-name-pyright-scope)
make lint        # every lint-marked test: the lint ladder and the size budget
make quick       # check, lint and the unit tests of the changed paths (the inner loop; ADR 0020)
make test        # pytest, unit only (no live, docker or lint tests), on PYTEST_WORKERS workers (default 4)
make generate    # the record JSON Schema, the reference docs, the parity table and the docs indexes (R09)
make verify      # check, typecheck, lint, then make test-cov and make coverage (coverage >= 80); CI runs these checks in parallel jobs
make test-live   # live tests; needs the keys in .env; LIVE_GROUP=<kind> or shared runs the group of one CI job
make test-docker # docker-marked tests; needs a docker daemon
make docker-image  # the framework image coder-eval-agent:<version> and :latest
make test-windows  # the Windows job's checks: make test, then coder-eval --help and the agentless smoke
make test-windows-smoke  # hello_date with Claude through Bedrock, as the windows-smoke job runs it; needs API_BACKEND=bedrock, the Bedrock credential and claude on PATH
make verify-noextra  # three venvs: the base install, [all], and [all] without [uipath]; each refuses at plan the task whose package it lacks (ADR 0002#extra-optional-task-needs)
make test-proxy  # the LiteLLM proxy callback tests, with the proxy's own lock (tools/litellm_proxy/uv.lock); needs the network
make audit       # pip-audit and bandit; needs the network (ADR 0020#make-audit-stays-out)
make docs        # the docs site with mkdocs --strict, into tmp/site
```

`make help` lists every target. A hook in `.claude/settings.json` runs ruff after each edit of a
Python file. The git `pre-commit` hook blocks a commit until `make check lint` passes (ADR 0020).

## Layers

Dependencies point down only:

```
schema → kernel → env → harness → grading → resolve → pipeline → reports → cli
```

`src/coder_eval/` holds `__init__.py`, `spi.py`, `testing/`, and the layers:
`schema/`, `kernel/`, `env/`, `harness/`, `grading/`, `resolve/`, `pipeline/`, `reports/` and
`cli/`. A package is created by the change that fills it, not before. Built-in harnesses are
SPI packages under `harnesses/`: `coder-eval` installs `none` and Claude Code, and Codex,
Antigravity, OpenCode, Pi, Grok Build and Freehand are the extras of their kind, with `[all]` for
every one (ADR 0002#harness-extra-named-kind). The Claude Code plugin lives in `plugins/coder-eval/`;
UiPath code lives in `vendors/uipath/` behind the `[uipath]` extra, and the Harbor export in
`vendors/harbor/`; the LiteLLM proxy and its callback live in
`tools/litellm_proxy/`, outside the package, beside the release and repository tools in `tools/`.
`src/coder_eval_adapter/` is the session adapter's launcher and protocol, a second top-level
package that imports the standard library only (R16); the host imports its protocol names.
`fixtures/legacy/` holds the 0.12.7 records that `migrate` and the Evalboard bridge read.

## The two living files

- `docs/adr/`: ADR 0001 is the policy for the ADRs, `docs/design/architecture.md` and the
  backlog. A phase that decides something writes the ADR before it writes the code. A review
  finding that no check guards yet goes in `docs/design/backlog.md`.
- The lint ladder in `tests/lint/README.md`, enforced by every test with the `lint` marker,
  which `make lint` runs. The AST rules are in `tests/lint/rules/`; import-linter holds the
  layers, the plugin boundary and the vendor SDK boundary (only a plugin's `adapter.py` imports
  its SDK). Once a rule is on, it stays on, unless an ADR deletes it as ADR 0020#rule-once-stays-unless
  allows. A `# noqa` for an `R` rule names a reason and an ADR (R11).

## Rules

- Live tests use the low-cost model of their kind (`tests/live/models.py::LIVE_MODELS`).
  Never Opus. There is one exception: the two-model live case also runs a Sonnet
  sub-agent (ADR 0020#live-tests-use-haiku).
- A live test spends money on a real model. Ask before a live run.
- No module over 800 lines and no class over 600 lines, in every shipped package. The
  package has no line total (ADR 0020#size-budget-module-limit). No function over 50 statements, in
  every file that ruff reads, the tests included (ADR 0020#size-budget-module-limit).
- Every YAML-facing model is `extra="forbid"`. Every record model is `frozen=True`.
- Unmeasured is `None`, never `0`.
- `spikes/` is local, untracked, throwaway evidence for an ADR. Git ignores it. Nothing in
  `src/` or `tests/` imports it. The ADR records the result; a clone does not have the spike.
  A spike is deleted when its ADR records the result.
- Prose holds no calendar date and no history: it states what the system does now (ADR 0001#prose-holds-no-calendar).
- Temporary files go in `tmp/`, not `/tmp`; `make clean-scratch` removes what is older than 7 days.
  Plans go in `c/` (ignored); a finished plan moves to `c/done/` with its siblings.
- A test leaves nothing in the temp directory. The root `conftest.py` fails a test that does
  (ADR 0020).
- A change reaches `main` through a pull request; the required checks are the jobs of
  `.github/workflows/pr-checks.yml`.

## Workflow

Plans come from `/coder-eval-create-plan`, are implemented by
`/coder-eval-implement-plan <plan> [isolated]` (with `isolated`, each phase is implemented in a
clean subagent) and reviewed by `/coder-eval-code-review [simple|full|axes]`: `simple` (the
default) is one reviewer agent, `full` runs the lens workflow
`.claude/workflows/coder-eval-code-review.js`, and `axes` runs the scored 8-axis workflow
`.claude/workflows/coder-eval-code-review-axes.js` (`axes all` reviews the whole codebase).
`/coder-eval-code-review pr:<N> [axis:<list>] [--post-comment] [--allow-fork[=<sha>]] [--full]` reviews a pull
request in a worktree, report only, with agents that can only read it; without `--allow-fork` it
refuses a fork or a bot.
The review contract is `.claude/shared/code-review.md`, the axes are
`.claude/shared/review-axes.md`, and the shared rubric is `.claude/shared/review-rubric.md`.

## Design Principles

- **DRY** — field descriptions, validation, and docs defined once in Pydantic models
- **Single source of truth** — schema models are authoritative for parameter definitions
- **Type safety** — full checking with Pydantic and Pyright
- **YAGNI** — don't add complexity until actually needed
- **KISS** — keep it simple
- **Clean code** — no dead code, all imports used, all tests passing
- **Greenfield project** — no compatibility burden beyond the 0.12.7 records that `migrate`
  and the Evalboard bridge read
- **Delete before you guard** — before you add a lint rule, doc paragraph, criterion
  type or config field, try to delete the pattern that needs it. A new type that
  subsumes an old one removes the old one in the same change (no back-compat burden)
- **Comments are a last resort** — default to ZERO comments. Names, types and small
  functions carry the meaning. A comment is allowed ONLY when it records something the
  code cannot say (ADR 0001#docstring-states-contract)
- **A docstring states the contract, not the history** — what a caller must know to call
  it correctly (ADR 0001#docstring-states-contract). A `Rationale:` line is rare: it marks a
  module where the obvious edit breaks a decision, and it lives in the module docstring
  (ADR 0001#decision-cited-only-where).
