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
  and its bucket is not `ungraded` or `infra_error`, whatever its weighted score: a graded execution
  fact, or a grade where no gating result measured anything, is a verdict. A set that
  `tally.py::unmeasured_set` names has no rate, no suite, run or variant mean score, and no
  replicate statistics. When any variant is such a set, the stored Welch p-value and the paired
  comparison are absent too.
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
  no graded row, its tally is an `unmeasured_set`, or the verdict has a `not_evaluated_reason` (ADR
  0015#suite-criteria-come-from-grades), and `failed` otherwise; a run that grades exits 1 for both.
- <a id="suite-criteria-come-from-grades"></a>**A suite's criteria are the criteria its rows were
  graded with.** A grade records its criteria in `Grader.success_criteria` only when they differ
  from the plan's, and `grading/suite.py::with_verdicts` reads them from each row's last grade, else
  from the plan. When the graded rows of one (variant, suite) carry different suite shapes
  (`_suite_shape`) and one of them declares `suite_thresholds`, the verdict is `not evaluated`, with
  a `not_evaluated_reason`. `evaluate`, `report`, `aggregate` and `run --resume` thus give one
  verdict after an edited re-grade, and `plan.json` stays the one record of the planned criteria. A
  grade-only run (`evaluate`) reads no gate for its exit code; a later grading run exits 1 for it.
- <a id="suite-mean-counts-measured"></a>**The suite mean counts measured and failed rows only, and
  a failed row scores 0.0.** A row in `FAILED_BUCKETS` with no grade or `criteria=[]` adds 0.0 to
  the mean and `failed_row_result` at each position, so an agent that fails a hard row cannot raise
  the suite's score by leaving it. A counted row that did not fail and whose weighted score is
  `Unmeasured` leaves the mean. When every counted row failed, the mean is `Measured(0.0)`, unless
  the suite's tally has ungraded rows and no measured row
  (`schema/records/tally.py::nothing_was_measured`): then the mean is `Unmeasured`, as the pass rate
  is. With no counted row it is `Unmeasured`.
- <a id="unseeded-stratified-draw-seeded"></a>**An unseeded stratified draw is seeded by the run
  id.** With no `sample_seed`, a `sample_per_stratum` draw uses
  `resolve/dataset.py::derived_sample_seed(run_id, task_id)`. A new run draws again; `--resume`
  keeps the run id, draws the same rows, and its plan equals the stored plan.
- <a id="run-start-order-seeded"></a>**`run` starts the tasks in an order that the run id seeds.**
  `plan.tasks` keeps the declaration order, which every record and report reads;
  `pipeline/run.py::start_order` sorts the starts by replicate, then by a hash of the run id and the
  task id. `plan.json` records the run id, and `--resume` keeps it, so a resume starts in the same
  order. In path order the tasks of one skill start together, and their load meets one service at
  once (a rate limit, duplicate fixture projects, a busy docker daemon).
- <a id="permission-mode-null-any"></a>**`permission_mode: null` in any layer is the same as leaving
  the key out.** A config parse drops it and `resolve/merge.py::merge_layers` skips it
  (`NULL_IS_ABSENT`). So a `null` never turns a task's `plan` into `bypassPermissions` (ADR
  0003#unset-permission-mode-bypasspermissions).
- <a id="removed-key-refused-fix"></a>**A removed key is refused with its fix; a `null` value is
  dropped.** Every input model derives from `schema/inputs/base.py::Input` and refuses each key of
  its `removed_keys` with a message that names the fix, before `extra="forbid"`. A `null` is
  dropped, so a stored `plan.json` that holds the key as `null` loads and compiles to the same
  `plan_digest`. In an experiment's `agent` dict and in `-D`, the merge refuses the key with the
  same hint, `null` included. A key that only a kind config removed is the exception, because the
  merge does not know the kind (`resolve/merge.py::unknown_key_error`).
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
- <a id="simulator-thinks-first"></a>**The simulated user thinks before it answers.** Each simulator
  call asks for extended thinking: a fixed budget of
  `harness/simulator.py::SIMULATOR_THINKING_TOKENS` where the model takes one
  (`kernel/llm/transport.py::takes_a_thinking_budget`), else adaptive thinking under the same total
  cap. Without thinking, the user did not say the stop token on dialogs that were complete: in
  a replay of recorded dialogs, thinking raised the stop rate on the control dialogs from 86 % to
  96 %. A model with adaptive thinking decides whether it thinks, and can spend the whole cap and
  leave no text. An empty message never reaches the agent: it ends the dialog as a simulator
  failure, as does a call that a model without extended thinking refuses.
- <a id="simulator-effort-adaptive-only"></a>**`simulation.effort` is only for a model that takes only
  adaptive thinking.** `plan` refuses it for another model
  (`resolve/routes.py::validate_simulator_effort`): a fixed budget is its bound, and some of these
  models refuse the parameter. The levels are the Messages API's, and no harness shares them.
- <a id="cut-reply-ends-dialog"></a>**A simulated reply that the provider cut or refused ends the
  dialog as a simulator failure.** The agent would answer half of a request, and its grade would
  measure the simulator. The row is an infrastructure error, so it leaves the pass rate, and `run
  --resume --retry-errors` runs it again. The error message holds the provider's reason, because the
  agent's own output can cause a refusal or fill the context window: a reader compares these counts
  between agents. A cut reply that holds the stop token ends the dialog as usual, because the agent
  never gets its text.
- <a id="scripted-dialog-sends-turns"></a>**A scripted dialog sends `simulation.turns` verbatim.**
  `turns[0]` is the first prompt, no model plays the user, and `plan` resolves no simulator route.
  The cap is `len(turns)`, so the dialog ends after the last turn with stop reason `max_turns`,
  unless a turn ends it early. The cap is the `SimulationConfig.turn_limit` property, not an
  assigned `max_turns`: an assigned field counts as set, and the merge then refuses a variant that
  replaces `turns` with a list of another length. A model-user field beside `turns` is refused at
  `plan`, not by the model's validator, so a stored `plan.json` still loads after a default such as
  `model` changes.

## Alternatives rejected

- **A `suite.json` and an `experiment.json` beside the rows, as records.** Each derives the row
  counts again and drifts from `run.json`. The Evalboard bridge writes the 0.12.7 files as views
  that nothing reads back (ADR 0030#bridge-writes-0-12-rollups).
- **Draw from OS entropy when no seed is set.** `RunStore.write_plan` refuses the new sample, so a
  stratified run cannot resume.
- **Shuffle `plan.tasks` itself.** The rows of `run.json` and the 0.12 roll-ups that the bridge
  writes (the `task_summaries` of `experiment.json` among them) then no longer follow the
  declaration order.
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
