# 0015. Tallies, suites, experiments, the prompt and the config overlay

## Context

A run's across-row numbers are rates over rows, a suite's verdict and an experiment's comparison of
variants. Two surfaces that each derive a number publish two numbers for the same run. A failed row
must not leave the score that it lowers. The experiment's layers, the CLI overrides and the prompt
steps resolve in one fixed order (arch#resolution-plan). The prompts that the agent and the
simulated user get are part of the measurement.

## Decision

- <a id="rollup-one-rate-rule"></a>**`run.json` holds every across-row number, and `rollup` is its
  one rate rule.** `RunStore` attaches the suite verdicts and the experiment statistics through
  `grading/suite.py::with_verdicts` when it builds the index, and every surface reads the index. A
  record stores nothing that a reader can derive. A row counts as measured when it carries a grade
  and its bucket is not `ungraded` or `infra_error`, whatever its weighted score: a graded
  execution fact, or a grade where no gating result measured anything, is a verdict. A set that
  `tally.py::unmeasured_set` names has no rate and none of these numbers: the suite mean, the run.md
  mean, a variant's experiment Score and replicate statistics (mean, CI and Wilson interval), and,
  when any variant is such a set, the stored Welch p-value and the paired comparison.
- <a id="after-execution-fact-nothing"></a>**After an execution fact, nothing is scored.** When the
  outcome is in `EXECUTION_FACT_OUTCOMES`, `grading/grade.py::build_grade` puts the results in
  `diagnostics`, `criteria` is empty, the verdict is `FAIL`, the weighted score is `Unmeasured` and
  `reference_similarity` is `Unmeasured`. A token or cost budget is an execution fact, as a timeout
  is: a score graded after the stop is a verdict on an unfinished workspace.
- <a id="suite-gate-exists-only"></a>**A suite gate exists only where a criterion declares
  `suite_thresholds`, and a declared gate that nothing measured fails.** A suite with no thresholds
  is ungated, not failed. A criterion with thresholds and no measured score records
  `missing_aggregator`, and every check fails. A suite verdict is per variant.
  `grading/suite.py::gate_verdict` calls a gate that did not pass `not evaluated` when the suite has
  no graded row, its tally is an `unmeasured_set`, or the verdict has a `not_evaluated_reason`
  (#suite-criteria-come-from-grades), and `failed` otherwise; a run that grades exits 1 for both.
  `grading/suite.py::with_verdicts` gives a verdict that did not pass, over a suite with no graded
  row or an `unmeasured_set` tally, the `not_evaluated_reason` `0 measured rows`
  (`NO_MEASURED_ROW`), so the record says why. `reports/templating.py::gate_text` shows the same
  words for a stored verdict that has no reason, so a verdict with the reason and one without it
  read the same.
- <a id="suite-criteria-come-from-grades"></a>**A suite's criteria are the criteria its rows were
  graded with.** A grade records its criteria and their `suite_thresholds` in
  `Grader.success_criteria` only when they differ from the plan's (an operator's task file), and
  `grading/suite.py::with_verdicts` reads them from each row's last grade. A row whose grade records
  none (the plan's criteria were run, or a migrated 0.12.7 grade) takes the plan's criteria. When the
  graded rows of one (variant, suite) carry criteria of different suite shapes (the `type` and the
  `suite_thresholds` at each position) and one of those shapes declares `suite_thresholds`, the
  verdict is `not evaluated`: it has a `not_evaluated_reason`, no aggregates and an unmeasured mean.
  When no shape declares `suite_thresholds`, the suite stays ungated (#suite-gate-exists-only): its
  verdict uses the suite's criteria, and a row whose grade does not align with them leaves the
  aggregates. `evaluate`, `report`, `aggregate`
  and `run --resume` thus give one verdict after an edited re-grade, and `plan.json` stays the one
  record of the planned criteria. A grade-only run (`evaluate`) reads no gate for its exit code; it
  prints the reason, and a later grading run exits 1 for it.
- <a id="failed-row-scores-zero"></a>**A failed row scores 0.0 in the suite.** A row in
  `FAILED_BUCKETS` with no grade or `criteria=[]` adds 0.0 to the mean and `failed_row_result` at
  each position. An agent that fails a hard row thus cannot raise the suite's score by leaving it.
- <a id="suite-mean-counts-measured"></a>**The suite mean counts measured and failed rows only.** A
  counted row that did not fail and whose weighted score is `Unmeasured` leaves the mean. When every
  counted row failed, the mean is `Measured(0.0)`, unless the suite's tally has ungraded rows and no
  measured row (`schema/records/tally.py::nothing_was_measured`): then the mean is `Unmeasured`, as
  the pass rate is. With no counted row it is `Unmeasured`.
- <a id="unseeded-stratified-draw-seeded"></a>**An unseeded stratified draw is seeded by the run
  id.** With no `sample_seed`, a `sample_per_stratum` draw uses
  `resolve/dataset.py::derived_sample_seed(run_id, task_id)`. A new run draws again; `--resume`
  keeps the run id, draws the same rows, and its plan equals the stored plan.
- <a id="permission-mode-null-any"></a>**`permission_mode: null` in any layer is the same as leaving
  the key out.** A config parse drops it and `resolve/merge.py::merge_layers` skips it
  (`NULL_IS_ABSENT`). So a `null` never turns a task's `plan` into `bypassPermissions` (ADR
  0003#unset-permission-mode-bypasspermissions).
- <a id="removed-key-refused-fix"></a>**A removed key is refused with its fix; a `null` value is
  dropped.** Every input model derives from `schema/inputs/base.py::Input` and refuses each key of
  its `removed_keys` with a message that names the fix, before `extra="forbid"`. A `null` is
  dropped, so a stored `plan.json` that holds the key as `null` loads and compiles to the same
  `plan_digest`. The merge refuses the key in an experiment's `agent` dict and in `-D`, `null`
  included, with the same hint. A kind config's hint reaches an agent block of a task YAML, by its
  `type`, and an `agent.by_type.<kind>` entry of an experiment layer (`resolve/layers.py`). One rule
  applies to `-D` and to a plain experiment `agent` dict. A key that another installed kind has as
  a field, such as `sdk_options`, passes the merge walk and gets the kind's hint when the kind is
  known (`resolve/overrides.py` for `-D`, the kind config's validation for the dict); in the dict,
  a `null` value of such a key is dropped, as the base rule drops it. A key that no
  kind has as a field, such as `tool_output_token_limit`, gets the generic "unknown field" message:
  `resolve/merge.py::validate_paths` and the merge walk refuse it before the kind is known, and
  `resolve/merge.py::unknown_key_error` gives no hint of a kind config.
- <a id="variant-prompt-replaces-defaults"></a>**A variant prompt replaces, a defaults prompt is a
  guarded fallback, and the mutations run last.** A variant `initial_prompt` replaces the task's and
  skips every mutation. Only a task that needs a prompt (`TaskDefinition.needs_prompt`) takes the
  defaults prompt. The mutations apply after the CLI overrides; a `${row.x}` in a layer's prompt is
  not substituted.
- <a id="simulator-reads-description-own"></a>**The simulator reads the task description, its own
  rules and the fenced replies.** `description_of` is the one place that makes a `TaskDescription`,
  so no reference, criterion or rubric reaches the simulator. `UNTRUSTED_FRAMING` is in the system
  prompt and names each `agent-reply` block as untrusted data. The model is `simulation.model`, not
  the route's.
- <a id="scripted-dialog-sends-turns"></a>**A scripted dialog sends `simulation.turns` verbatim.**
  `turns[0]` is the first prompt, no model plays the user, and `plan` resolves no simulator route.
  The cap of a scripted dialog is `len(turns)`, so it ends after the last turn with stop reason
  `max_turns`; a turn that ends the dialog early (a crash, a timeout, a run limit, the
  `max_total_tokens` budget) ends the script.
  The cap is the `SimulationConfig.turn_limit` property, not an assigned `max_turns`: an assigned
  field counts as set, and the merge then refuses a variant that replaces `turns` with a list of
  another length. A model-user field beside `turns` is refused at `plan`, not by the model's
  validator, so a stored `plan.json` still loads after a default such as `model` changes.

## Alternatives rejected

- **A `suite.json` and an `experiment.json` beside the rows, as records.** Each derives the row
  counts again and drifts from `run.json`. The Evalboard bridge writes the 0.12.7 files as views
  that nothing reads back (ADR 0016#bridge-writes-0-12-rollups).
- **Draw from OS entropy when no seed is set.** `RunStore.write_plan` refuses the new sample, so a
  stratified run cannot resume.
- **The untrusted label in the user message only.** The agent's reply can imitate or contradict it.
- **The route's model for the simulator.** An A/B over subject models then also compares two
  interlocutors.

## Consequences

- A new across-row number is computed in `grading/suite.py` or `grading/experiment.py` and attached
  in `with_verdicts`.
- A subclass that sets its own `removed_keys` names only its own keys: `Input` merges in the keys of
  its bases.
- A change to what the agent or the simulator is sent changes the scores; `pipeline/rederive.py`
  must give the replay the same first prompt.
