# coder_eval review axes (shared)

The axis contract of `/coder-eval-code-review axes`. The workflow
`.claude/workflows/coder-eval-code-review-axes.js` gives each axis to its own agent, scores each
axis from its findings, and writes a scored report. The finding format, the false-positive list
and the lens checks are in `.claude/shared/code-review.md`. The scale is
`.claude/shared/review-rubric.md` → **Severity rubric**. This file adds the parts that only the
axis mode uses: the axes, the anchors of each axis, the starting points, the techniques, the
synthesis passes and the score.

The axis numbers, names and slugs are also the `AXES` literal of the workflow. A workflow
script cannot read a file, so change the two together.

---

## Axis catalog

| # | Axis | Slug | Scope |
|---|------|------|-------|
| 1 | Code Quality & Simplicity | `01-code-quality` | Dead code, KISS/DRY, over-engineering, a second copy of a formula, comments and docstrings against ADR 0001#docstring-states-contract. The size budget is a lint test; do not report it again. |
| 2 | Types & Records | `02-types-records` | `Any` and casts, `Literal`/enum against free `str`, Pydantic fields, `extra="forbid"` (R01), `frozen=True` records, discriminated unions, `Score` matched exhaustively (R03), unmeasured is `None` (R04), `schema_version`, the generated schema (R09). |
| 3 | Test Health | `03-test-health` | A behaviour with no test that fails without it, assertions that pass for the wrong reason, decoders tested by replay, mocks with `spec=`, conformance cases in `coder_eval.testing`, markers, temp-dir hygiene, coverage gaps. |
| 4 | Security & Isolation | `04-security-isolation` | The execute/grade boundary (rules 5 and 6), the environment scrub, credentials (in argv, in a log, expiry during a run), shell quoting, untrusted text in a judge or simulator prompt, docker uid and mounts, CI workflow permissions, the LiteLLM proxy. |
| 5 | Architecture & Layers | `05-architecture` | The layer contract, the seven rules, one writer per fact (R02), a decoder stays pure (R10), the SPI and the plugin boundary, no kind name outside `harnesses/` and `vendors/` (R07), the session adapter (R16). |
| 6 | Process Lifecycle & Errors | `06-lifecycle-errors` | Spawn, kill, timeout, reap and retry; every handle closed on every path; `ClosedAttempt` against a raise; the deadline as runner state; the retry rule; Windows (Job Objects, `taskkill`, pipes); swallowed exceptions; fail loud against degrade. |
| 7 | API Surface & Docs | `07-api-docs` | The CLI and its surface snapshot, `RunOptions`, task and experiment YAML, the five-layer merge, plan-time refusals and their messages, the plugin skills, docs and ADRs that contradict the code, prose with a date or history. |
| 8 | Evaluation Correctness & Parity | `08-eval-correctness` | Anything that changes a score or a status for identical agent output; usage, cost and pricing across harness kinds; judge determinism; resume and stale artifacts; parity between harness kinds; 0.12 parity; the skills corpus; the Evalboard bridge; the nightly blast radius. |

---

## Severity anchors

The **Severity rubric** of `.claude/shared/review-rubric.md` is the one scale. These rows are
examples on that scale, so that each axis calibrates the same way. If an anchor and the rubric
disagree, the rubric wins. When you are torn between two levels, pick the lower one, except under
the **Axis 8 blocker rule** below.

| Axis | 🔴 Critical | 🟠 High | 🟡 Medium | 🔵 Low |
|------|-------------|---------|-----------|--------|
| **1** | Dead code on a live path that makes a reader believe a wrong contract | Duplicated logic in 4 or more sites; a new flag, enum or alias layer for state that existing state already gives; a second source of truth for one number | Duplication in 2–3 sites; a special case where a general mechanism exists; an abstraction for one call site | A name; a comment that restates code |
| **2** | A type hole that lets a malformed task YAML pass validation and run with a different meaning | A record model that is not frozen; `Any` in an SPI type that plugins implement; a `0` that stands for unmeasured | A YAML-facing model with no `extra="forbid"`; a free `str` where a `Literal` exists; a `# type: ignore` with no reason; a field description that contradicts the validator | A missing annotation on a private helper |
| **3** | No test for a status or failure path that decides `final_status` | A logic fix with no regression test; a decoder change with no replayed stream; a test that passes when the behaviour is wrong; a flaky test that hides a race | A missing edge case for one criterion or one parser; a mock without `spec=` | A duplicate test; test readability |
| **4** (CVSS v3.1) | 9.0–10.0: grading material readable by the agent; a secret in a log or a record; agent text run as root by a grade | 7.0–8.9: an unquoted value in shell text that a task YAML controls; a credential on a command line; a workflow with write permission that runs untrusted code | 4.0–6.9: untrusted text in a judge prompt without the fence; a scrub that misses one variable; a known-vulnerable dependency off our call paths | 0.1–3.9: a `# nosec` without its reason |
| **5** | A coupling that breaks an extension point (the kernel assumes one harness kind) | A second writer for a fact on disk; I/O, a clock or pricing in a decoder; a layer import worked around with a local import; a vendor SDK on the host | Drift between two harnesses that implement one contract; a mode flag where a type would hold the boundary | A module that could split for cohesion but is not painful now |
| **6** | A leak that grows across replicates (process, container, temp directory); a crash recorded as a pass | A broad `except` that swallows a specific error class; a timeout handled by a relied-on exception; a retry after tool calls; a Windows kill that leaves the tree alive | An error path that loses its context; a reap budget shared with the interrupt budget | An error message that could name the field |
| **7** | A setting accepted with a different meaning (rule 7), so results are wrong | A CLI or YAML change that a consumer sees with no CHANGELOG line; a refusal that refuses a whole corpus file without cause | A doc, ADR or `Field(description=...)` that contradicts the code; overlapping knobs for one feature; a refusal message that does not say what to do | Help text; a stale example |
| **8** | A score or `final_status` that changes for identical agent output; a torn or mis-loaded record | A status in the wrong bucket; a mean or rate over unmeasured values; cost or usage counted twice or dropped on a side path; a parity gap between kinds that no xfail states | A report that lacks a field needed to compare runs; a bridge field that renders empty | A convenience that is missing |

**Axis 4** findings carry a CVSS v3.1 vector, and its base score sets the column (the rubric's
**Security findings** rule).

**Axis 8 blocker rule.** A change that can alter a task's score or `final_status` for identical
agent output is 🔴 or 🟠. Examples: a stale artifact that survives a resume; a status
classifier that puts a value in the wrong bucket; a filter that drops rows from the numerator or
the denominator of a rate; a headline number that depends on dict order, a clock or an unseeded
sample; a record that mis-loads after a schema change. If you are not sure whether it is a
blocker, it is one.

---

## Starting points

Entry points, not complete lists. Follow the imports, and use the package list in the prompt so
that no package is invisible to an axis. Every axis reads `docs/design/architecture.md` first.

- **1 — Code Quality & Simplicity**: the largest modules of each layer (`pipeline/run.py`,
  `pipeline/execute.py`, `harness/runner.py`, `grading/grade.py`, `resolve/plan.py`,
  `reports/`), then each `harnesses/*/` package. Report over-engineering, not only style: a new
  layer for state that exists, a flag where a Null Object does, a list of special cases. Grep for
  a second computation of each number that two views show. Use the radon output when it is given.
- **2 — Types & Records**: `schema/` (`inputs/`, `records/`, `status.py`, `json/`), `spi.py`,
  `kernel/facts.py`, `kernel/reducer.py`, then the config model of each harness. Check each
  record model and its readers (`pipeline/legacy/compat.py` `task_json_view`, `reports/`,
  `pipeline/resume.py`, `pipeline/legacy/bridge.py`).
- **3 — Test Health**: `tests/unit/`, `tests/contract/` (`harness/test_kind_parity.py`),
  `src/coder_eval/testing/` and the `tests/` of each harness and vendor. Use the per-file
  coverage gaps given in the prompt. For each public behaviour, a gate that turns a gap into a
  score and a record that is rebuilt from events, ask for a test that fails without it (for a
  rebuilt record: a parity test over `model_fields`, not a chosen subset).
- **4 — Security & Isolation**: `env/` (`grade_env.py`, `workspace.py`, `home.py`, `docker*.py`,
  `local.py`, `recorder.py`), `pipeline/redact.py`, `grading/judge*.py`, `grading/agent_judge.py`,
  `harness/simulator.py`, each `adapter.py`, `tools/litellm_proxy/`, `.github/workflows/`. Grep for
  a secret that reaches a sink: `git grep -nE '(log|logger|print|echo|console)[^\n]*(token|secret|password|api[_-]?key|bearer|credential)'`.
  Use the bandit, pip-audit and CodeQL lines of the prompt.
- **5 — Architecture & Layers**: `docs/design/architecture.md`, the import-linter contracts in
  `pyproject.toml`, `spi.py`, `harness/base.py`, `harness/registry.py`, `grading/registry.py`,
  `env/registry.py`, `pipeline/run_store.py`, `pipeline/run_layout.py`, `kernel/`, then one
  harness package of each shape (CLI, SDK through the adapter, bridge). Apply technique 6.
- **6 — Process Lifecycle & Errors**: `harness/` (`runner.py`, `attempt.py`, `kill.py`,
  `launch.py`, `adapter_process.py`, `session.py`), `env/local.py`, `env/windows_job.py`,
  `env/docker_proc.py`, `env/command_retry.py`, `kernel/` (`retry.py`, `cancel.py`, `close.py`,
  `limits.py`, `monitor.py`), `cli/interrupts.py`. Grep for `return`, `break` or `continue` in a
  `finally`; `except ...: pass`; `except Exception`. Decide for each path whether it must fail
  loud (a first-party or required failure) or degrade (an artifact that must always exist).
- **7 — API Surface & Docs**: `cli/`, `tests/unit/cli/snapshots/cli_surface.json`,
  `pipeline/options.py`, `resolve/` (`merge.py`, `layers.py`, `checks.py`, `contract.py`),
  `schema/inputs/merge_strategy.py`, `experiments/default.yaml`, `docs/` (`USER_GUIDE.md`,
  `TASK_DEFINITION_GUIDE.md`, `TASK_REFERENCE.md`, `CRITERIA.md`, `RECORD_FORMAT.md`,
  `agents/`, `adr/`), `plugins/coder-eval/`, `README.md`.
- **8 — Evaluation Correctness & Parity**: `schema/status.py`, `grading/` (`scoring.py`,
  `stats.py`, `classification.py`, `grade.py`, `judge.py`, `suite.py`, `experiment.py`),
  `kernel/pricing.py`, `pipeline/cost_join.py`, `pipeline/resume.py`, `pipeline/rederive.py`,
  `pipeline/fold.py`, `reports/row_facts.py`, `pipeline/legacy/`, the usage decoding of each
  harness, `tests/contract/harness/test_kind_parity.py`. Parity sources: the 0.12 checkout
  `../coder_eval` and the skills corpus (`$SKILLS_REPO_PATH`, else `../skills`); if one is absent,
  say "parity not checked". State the nightly blast radius: a record key, the bridge, the CLI
  output and the run layout are the contract that `coder_eval_uipath` and Evalboard read.

---

## Techniques

Run these while you read. The lens checks of `.claude/shared/code-review.md` also apply: the
edge-case table of **Lens: correctness**, the composition and seam checks of **Lens: boundary**,
the grep of **Lens: ripple**, and the guard soundness of **Lens: tests**.

1. **Grep the old name.** For a renamed or deleted symbol, key, flag, variable or path, grep
   every tree (the list in **Lens: ripple**). A hit that nobody updated is a finding.
2. **Compare parallel paths.** Local and docker environments; Linux and Windows; the eight
   harness kinds against one contract; `task_json_view`, `reports/` and the bridge for one
   record field; `run`, `evaluate` and resume for one pipeline step. A divergence is a finding
   even when each side is correct alone.
3. **Check exhaustiveness.** For each closed set (a status, a `Score` variant, a criterion
   `type`, a harness kind, an enum of `schema/inputs/enums.py`), check every dict, `match` and
   filter that reads it. A fall-through to a default must be a decision.
4. **Trace special-character ids.** A task id or a dataset row id (`suite/row`) that becomes a
   path, a file name, a temp prefix, a container name or a cache key must be encoded for that
   use.
5. **Check the inverse of each guard.** For a rule "if X then Y must be set", check that "if not
   X then Y must be absent" is also enforced, or say why not.
6. **Check extension-point conformance.** For each registered harness, criterion, environment
   and report view: it registers through its SPI entry-point group, it has a contract or checker
   entry and a `coder_eval.testing` case, it honours each setting with one meaning or refuses it
   at `plan` (rule 7), and it records the applied values beside the requested ones. For a
   harness: the decoder is pure, the kernel owns the process, every exit path closes the
   attempt, and the usage of each turn reaches the cost join. A member that registers but breaks
   its contract is an architecture finding.

---

## Synthesis passes

Two agents run after the findings are merged. Each item names the changed or reviewed file that
triggers it, and carries a severity from the anchors.

**What's missing.** What should exist or change but does not. It is not tied to one line.
Buckets:
- `parallel-paths` — one side of a parallel pair (technique 2) changed or exists, the other not.
- `tests` — a branch, public function, validator, CLI flag or report row with no test.
- `downstream-consumers` — a number, a classification or a formula that changed in one place;
  every rate, mean and gate that reads it.
- `display-mapping` — a dict or a view that does not cover a value of a closed set.
- `nightly-consumers` — the effect on the nightly run, the skills corpus, the Evalboard bridge
  or `coder_eval_uipath` is not stated.
- `unstated-behaviour` — the change alters a behaviour that a user or a consumer can see, and the
  author's description does not state it. Use it only when the prompt gives a description.

**Harness loop.** What stops a class of finding from coming back. Follow
`.claude/shared/review-rubric.md` → **Harness loop** in its order: first a type that makes the
defect unrepresentable; then a cheap guard — a unit test, a Pydantic validator, a ruff or
pyright setting, an import-linter contract, or a new `Rxx` rule in `tests/lint/rules/` with its
ladder row in `tests/lint/README.md` and its decision in ADR 0020; else a row for
`docs/design/backlog.md`. For each item, name the findings it prevents. If a defect cannot be
caught statically, say why. Do not invent a rule for a defect that did not occur.

---

## Score

The workflow computes the score; an agent never does.

```
score = max(0, 10 − 3.0·🔴 − 1.0·🟠 − 0.5·🟡 − 0.1·🔵)    rounded to one decimal
```

A refuted finding does not count. An unconfirmed finding counts: it stays open. A merged group
counts once, under the axis of its kept finding, at the severity that the merge agent gives. The
overall score is the mean of the reviewed axes. The weakest axis is named. An axis whose agent
failed has no score and is listed as missing, never as clean.
