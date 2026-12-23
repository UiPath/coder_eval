# 0014. What `plan` refuses and what it warns about

## Context

`compile_plan` turns the task files, an experiment and the CLI overrides into one frozen plan
(arch#resolution-plan). A failure that is demoted to a skip lets a suite go green over tasks that it
never measured, and a check that runs only at grade costs a paid agent run before it shows a typo. A
downstream corpus must still plan while its authors clean it.

## Decision

- <a id="three-outcomes-refusal-skip"></a>**`plan` has three outcomes: a refusal, a skip and a
  warning.** The only skip is a task with `skip: true`; no failure is demoted to a skip. A file that
  the loader cannot read is a `PlanError`.
- <a id="setting-honoured-meaning-refused"></a>**A setting is honoured with its meaning, or refused
  at `plan`.** No harness maps a value to a near meaning, which would measure a run that the author
  did not ask for. Accepted-but-unapplied input is refused with the spelling that works.
- <a id="one-pass-reports-every"></a>**One pass reports every refusal of every file.** Every check
  of a task runs, in one order, and each refusal is reported. A refusal discards the whole fan-out
  of its file, so a plan never holds part of a file.
- <a id="run-records-refused-file"></a>**`run` and `execute` record a refused task file as an error
  row.** They plan and run every other file. Each refused file is one unresolved plan entry per
  variant, with outcome `REFUSED`, status `ERROR` and category `task_invalid` on the `task`
  boundary, so the row counts against the pass rate and the run exits 1. The file stays the unit,
  and a suite is one dataset file, so a refused suite has no suite verdict. `plan`, `evaluate
  <task>`, `export` and the bench still refuse. On resume the row stays an error, and
  `--retry-errors` records it again; a fixed file or a changed refusal text changes the plan, so
  `--resume` refuses the run. arch#plan-checks says which failures stop the run.
- <a id="input-files-carry-no-version"></a>**Task, experiment and dataset files carry no format
  version.** The input models are the format, and a key that a release removed is refused with its
  fix (ADR 0015#removed-key-refused-fix). A record carries `schema_version` because a reader reads
  the records of older releases (ADR 0004#every-json-record-carries); coder-eval reads an input
  file only with the models of the installed release.
- <a id="bool-never-number"></a>**A bool in a numeric input field is refused.** YAML reads `no` as a
  bool, and pydantic's lax mode turns a bool into 1 or 0, so `weight: no` makes a criterion
  informational with no word. The base `Input` refuses a bool in every field that admits a number
  and not `bool`, and the error names the field. ADR 0010#docker-agent-runs-uid refuses the same
  coercion for `sandbox.docker.user`.
- <a id="field-corpus-sets-warned"></a>**A `sandbox.limits` field that nothing applies is warned
  about, not refused.** The corpus sets these fields (arch#values-limits), and every corpus task
  must load (arch#contract-design-keeps).
- <a id="sensitive-extra-mount-warning"></a>**A sensitive extra mount is a warning, under docker
  only.** `resolve/checks.py::mount_warnings` warns for an `extra_mounts` source that is the HOME or
  overlaps a sensitive host path.
- <a id="build-context-template-material"></a>**`plan` refuses a build context or a template that
  holds the grading material.** Under docker, `docker build` sends the whole context into the image;
  under every driver, the agent's workspace is built from the template.
  `resolve/material.py::validate_build_and_template_sources` holds the cases. The rule is narrow
  because the corpus stages the reference as the starting files: 19 corpus tasks use the reference
  itself, and 1,077 have a template inside it. So a template that is or sits inside the reference
  passes when that reference neither is nor holds the task directory. A template that strictly holds
  the task directory, but not the reference or another grading path, is a warning
  (`template_reach_warnings`): it stages the task file and its criteria.
- <a id="harness-version-probed-execute"></a>**The harness version is probed at execute start, not
  at `plan`.** Under docker the CLI is in an image that `plan` may not have built or pulled.
  `preflight` checks only what the host can know; a version outside `version_range` fails the row
  before the workspace is built.
- <a id="authored-pattern-compiles-load"></a>**Every authored pattern compiles at load.** A regex, a
  replacement or a JMESPath `expression` validates in its model, so no grade or mutation path has an
  invalid-regex branch.
- <a id="digest-depends-only-on-run"></a>**A plan's digest depends only on what the run does.** The
  spelling of a task path and a value that the run never reads do not change it, so a resume of an
  unchanged task compiles the stored digest (arch#resume). The lenient or strict mode does not
  change the digest of a plan that both modes plan.
- <a id="lenient-mode-default-strict"></a>**The lenient mode is the default; `--strict` refuses.**
  `--strict` sets `PlanOptions.strict`, the only strictness switch, and refuses the legacy task keys
  (`resolve/load.py::LEGACY_TASK_KEYS`) and the inputs of ADR 0014#lenient-drop-removes-unhonoured. Every
  other unknown key is refused in both modes.
- <a id="lenient-drop-removes-unhonoured"></a>**The lenient drop removes the inputs that the harness
  cannot honour.** `resolve/contract.py::drop_unhonoured_fields` holds the list of the inputs. Each
  is one `IgnoredInput` in `TaskPlan.ignored`; only the warning and `plan.json` show it. The lanes
  of several kinds run one experiment and one corpus, so an input that one kind honours must not
  stop the others. A dropped `max_turns` leaves the run with no turn cap; `max_tool_calls` and the
  timeouts still bound it. An allowlist of ungranted entries only stays refused: an empty allowlist
  restricts nothing.
- <a id="run-refuses-keyless-direct"></a>**`run` and `execute` refuse a direct evaluation route on a
  host with no `ANTHROPIC_API_KEY`.** `plan` only warns, because the host that runs may have the
  key. `pipeline/admit.py::refuse_keyless_direct_routes` checks the simulator and, in a run that
  grades, each enabled `llm_judge`, before the run directory is written. Without it a dialog crashes
  on every row, and a judge escalates and leaves every row ungraded (ADR
  0013#criterion-does-not-turn). `evaluate` is not checked: it grades, and a judge that escalates
  leaves the row for a grade on a host with the key.

## Alternatives rejected

- **A warning at `run` for a keyless direct route, or a YAML field that names the evaluation route.**
  A warning lets a run spend every agent turn and record nothing gradable.
- **A per-file failure demoted to a skip.** A suite reports tasks that it never measured.
- **Stop the whole run on one refused file.** One bad file in a corpus of 1700 then measures
  nothing.
- **A `--strict` switch that restores the stop.** `--strict` decides what is refused, not what a
  refusal does; two switches would give four behaviours to test.
- **Keep the resolved variants of a refused file.** A variant comparison then holds a task on one
  side only.
- **Record a refused file as `BUILD_FAILED` or `CRASHED`.** The record then says that a build
  failed or an agent crashed, when nothing ran.
- **A host refusal on an infrastructure boundary.** It leaves the pass rate, so a suite goes green
  over tasks it never measured.
- **A warning for every unknown task key.** A misspelled key is then ignored with a line in a long
  log.
- **A required `schema_version` in each input file, which `plan` checks, and `migrate` for task
  files.** It adds a key to every task, and the hint of each removed key already names the change
  to make.
- **No lenient mode.** Most of the largest downstream corpus then plans on no harness but its own.
- **Compile a pattern in the checker at grade.** A typo is found after the paid runs, as an agent
  failure.
- **A `--strict` refusal for a reference reach.** The heuristic flags a task whose script reaches
  above `reference.directory` only in a path that the grade does not take, and that task passes.

## Consequences

- A new check is one `_collect` line that raises one of `RESOLUTION_FAILURES`.
