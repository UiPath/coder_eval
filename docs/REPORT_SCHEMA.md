---
description: >-
  How to read Coder Eval's machine-readable results — which file holds which
  fact, what run.json and task.json carry, where the old per-variant,
  experiment and suite numbers are now, and the consumer gotchas.
---

# Report Schema

Coder Eval writes machine-readable JSON next to every markdown and HTML report. This page
tells a consumer (a dashboard, a CI parser, an evalboard fork) which file to read for which
fact. The field tables are in the [Record Format](RECORD_FORMAT.md), which is generated from
the models, so it is always current. For the directory tree, see
[User Guide → Output Structure](USER_GUIDE.md#output-structure).

`plan.json`, `execution.json`, `run.json` and each `grades.jsonl` line carry `schema_version`
`"1"`. `trajectory.json` carries the ATIF version (`ATIF-v1.x`; `docs/RECORD_FORMAT.md` names the
one written), and its `extra.coder_eval` block carries its own `schema_version` `"1"`. A
`rows.jsonl` line and a `stream.jsonl` line carry no `schema_version`. A reader refuses an
unknown major version.
Every time stamp is UTC in ISO 8601, with a trailing `Z`.

## Who writes what

| File | Written by | What it holds |
| --- | --- | --- |
| `plan.json` | `run`, `execute`, `evaluate <task> <dir>` | The resolved plan: every task, variant and replicate, with the settings each one ran with. Frozen when the run starts |
| `<variant>/<task_id>/<NN>/stream.jsonl` | `run`, `execute` | The raw harness lines and the run events, appended as they arrive |
| `<variant>/<task_id>/<NN>/trajectory.json` | `run`, `execute`, `evaluate <task> <dir> --trajectory` (and `aggregate --rederive`) | The agent's steps, tool calls, tokens and cost, in [ATIF](GLOSSARY.md#atif) |
| `<variant>/<task_id>/<NN>/execution.json` | `run`, `execute`, `evaluate <task> <dir>` (and `aggregate --rederive`) | How the agent phase ended: the outcome, the error, the timing and the environment |
| `<variant>/<task_id>/<NN>/grades.jsonl` | `run`, `evaluate`, `run --resume` | One grade per line; the last line is the current verdict |
| `rows.jsonl` | every command that runs or grades a replicate, and `aggregate` for a row it rebuilt differently | One row summary per line, appended |
| `run.json` / `run.md` | every command that updates a run, and `aggregate` | The run index, its tallies and the report |
| `<variant>/<task_id>/<NN>/task.json` | the same commands as `run.json`, and `report --format html`; only for a replicate that has an `execution.json` | One file per replicate in the older per-task shape, for evalboard and older readers |
| `experiment.json`, `<variant>/variant.json`, `<variant>/<suite_id>/suite.json` | the same commands as `run.json`; `suite.json` only for a dataset-backed suite | The 0.12.7 roll-ups, for evalboard and older readers |

`coder-eval migrate` writes every record of an older run into a new `<run>-vnext` directory.
`evaluate <run_dir>` can also rewrite `trajectory.json` and `execution.json`, when it joins a
cost log from the LLM proxy that arrived late.

`<NN>` is the zero-padded replicate index. A dataset row adds `/<row_id>` after the task id.
Judge transcripts are in the replicate's `judge/` directory.

---

## `run.json` — `RunSummary`

**`run.json` is flat, not a `run → variant → task → replicate` tree.** It holds one typed row
per planned replicate (`rows`), and the tallies over those rows (`tallies`). The typed part is
the [`RunIndex`](RECORD_FORMAT.md#runindex) record; its JSON Schema is
`src/coder_eval/schema/json/run.schema.json`.

The file also carries the keys that older readers and evalboard use: `start_time`, `end_time`,
`total_duration_seconds`, `tasks_run`, `tasks_succeeded`, `pass_rate`, `environment_info`,
`framework_version`, `task_results` and others. They are computed from the typed part when the
file is written, in the older spelling: a score is a plain number or `null`, the model-turn cap
status is `MAX_TURNS_EXHAUSTED`, and `task_results[].duration` includes the grading time. A new
consumer reads `rows` and `tallies`.

The counts, rates and costs are computed once, when the file is written. Read them; do not
derive your own, because two consumers that derive their own numbers publish two different
numbers for the same run:

- `tallies.run` is the whole run. `tallies.by_variant`, `by_task`, `by_suite` and
  `by_variant_suite` are the same [`Tally`](RECORD_FORMAT.md#tally) grouped four ways.
- `pass_rate` is `succeeded / graded`. An error counts as a miss. An ungraded row, and a row
  that errored on infrastructure (the provider, the sandbox or the framework), are in neither
  side.
- `pass_at` holds pass@k and pass^k for each k from 1 to the most graded replicates of one
  problem (one variant, task and dataset row).
- `tallies.experiment` holds the cross-variant statistics when the run has two or more
  variants.

### `task_results[]` — the flat per-task row

`task_results` is one entry per replicate in the older flat shape: `task_id`, `variant_id`,
`replicate_index`, `status`, `weighted_score` as a plain number (or `null`), `duration`, the
token and cost fields, and the turn digest. It is kept for older readers. The typed row is the
[`RowSummary`](RECORD_FORMAT.md#rowsummary) in `rows`, whose scores are
objects that tell a measured score from an unmeasured one.

`duration` is end to end: the execute phase plus grading. Three keys show where the time went,
each in milliseconds and `null` when nothing measured it. They do not add up to `duration`: the
post-run, the time between turns and the overhead are in no key.

- `agent_wall_ms`: the sum of the agent's own turns, without setup, grading or a simulated user.
- `setup_ms`: the workspace build and the pre-run, inside the execute phase.
- `grading_ms`: how long the last grade took, after the execute phase.

The `run.md` "Latency" column is the execute phase, so it holds the setup but not the grading.
For a run migrated from the older format it is the older end-to-end duration, grading
included.

### Missing cost is never fatal

Pricing degrades; the evaluation does not. A model that is not on the rate card (the agent's, a
check's or the simulator's), a turn the backend never priced, a timed-out task that lost its
in-flight spend, a LiteLLM proxy record that matches no turn, a paid check that raised an exception
that its grade records, a judge agent that timed out or crashed, or a paid check that a dialog ran
between turns (`check_criteria: every_turn` or `both`) lowers a total and sets
`cost_complete: false`. The missing cost raises no error, books no zero and
does not change the exit code of a run. The one exception is `run_limits.max_usd`: when a task sets a
cost cap and the spend has no price, the agent is stopped, and the row ends as `ERROR`.

The two failures are not equal. The token counts stay on the record, so a missing cost can be
found again after the run. A failed run is lost: the tokens are spent, and the only way back is
to run it again. So Coder Eval records the gap and keeps going.

Treat a cost field as a lower bound when `cost_complete` is false. Do not read `null` as
`0.0`: "nothing could be priced" and "it was free" are different facts. `cost_incomplete`
counts the rows behind that floor. A row with no grade does not show what its checks spent, and
`cost_complete` does not say so.

---

## `task.json` — `EvaluationResult`

`task.json` is the per-replicate file in the older shape, written next to the records so that
evalboard and older scripts can read a run. It is built from the records of that replicate:

- the identity, the timing, the environment, the tokens and the cost come from `execution.json`;
- the turns and the tool calls come from `trajectory.json`;
- the criteria results and the weighted score come from the last line of `grades.jsonl`. The older shape
  has a place for the tokens and the cost of a judge only: what the check of a plugin's criterion spent
  is in `grades.jsonl`, and in the `judge_cost_usd` of its row in `run.json`.

A Python script can build the same view from the records with
`coder_eval.pipeline.legacy.compat.task_json_view`. The script first calls `load_harnesses()` of
`coder_eval.harness.registry` and `load_criteria()` of `coder_eval.grading.registry`: a record of a
plugin's type does not read without them. For a new consumer, read the three records directly:
[`ExecutionRecord`](RECORD_FORMAT.md#executionrecord),
[`Trajectory`](RECORD_FORMAT.md#trajectory) and [`Grade`](RECORD_FORMAT.md#grade).

### CriterionResult

Each grade holds one [`CriterionResult`](RECORD_FORMAT.md#criterionresult) per criterion: its
type, description, weight and pass threshold, its `score` (a measured value from 0.0 to 1.0, or
unmeasured), `passed` (`null` when the criterion produced no verdict), `status` (`evaluated`,
`not_evaluated` or `error`), the checker's text and, for a judge, a classifier or a command, a
typed `detail`. A criterion with `gating: false` is informational and is not in the gate.

### Post-failure criterion evidence

When the agent phase ended in a crash, a timeout, a budget stop, a build failure, or a dialog
that ended before the agent's first turn, no verdict can change the status: the replicate's
status is the outcome of the agent phase. The
deterministic, read-only criteria (file and artifact checks, and a `run_command` that the task
declares `read_only`) still run, and their results go to
the grade's `diagnostics` list, not to `criteria`. No judge runs after such a failure, and every
other criterion is `not_evaluated`.

### TurnRecord

The turns are in `trajectory.json`: one step per agent message, with its tool calls and their
results, and `extra.coder_eval.turns` with the timing of each turn. The row in `run.json` carries a short
digest of each turn (`iterations`: the duration, the tool-call count, and whether the turn
crashed), so that a renderer need not open the trajectory. See
[`Trajectory`](RECORD_FORMAT.md#trajectory) and
[`IterationDigest`](RECORD_FORMAT.md#iterationdigest).

### EarlyStopInfo

`execution.json` has an `early_stop` object only when the run stopped early; its presence is
the signal. It names the reason, the deciding criterion, and where in the run the stop fired.
See [`EarlyStopInfo`](RECORD_FORMAT.md#earlystopinfo).

---

## `variant.json` — `VariantAggregate`

coder-eval writes this file in the 0.12.7 shape as an Evalboard bridge view while the bridge is on;
no coder-eval module reads it, and a reader of the current layout
reads `run.json`. The per-variant numbers are in `run.json`, in
`tallies.by_variant["<variant_id>"]`: the same counts, the pass rate, pass@k and the cost
fields, as a [`Tally`](RECORD_FORMAT.md#tally).

## `experiment.json` — `ExperimentResult`

coder-eval writes this file in the 0.12.7 shape as an Evalboard bridge view while the bridge is on;
no coder-eval module reads it, and a reader of the current layout
reads `run.json`. With two or more variants, `run.json` has
`tallies.experiment`: per task, the best variant, a tie flag, the spread and every replicate's
score. With exactly two variants that each scored at least two tasks, it also has a Welch
t-test p-value, unless a variant's rows include ungraded ones and none is measured. See [`ExperimentStatistics`](RECORD_FORMAT.md#experimentstatistics) and
[A/B Experiments](AB_EXPERIMENTS.md).

## `suite.json` — `SuiteRollup`

coder-eval writes this file in the 0.12.7 shape as an Evalboard bridge view while the bridge is on;
no coder-eval module reads it, and a reader of the current layout
reads `run.json`. A dataset-backed suite's verdict is in `run.json`, on the tally
of each (variant, suite) pair: `tallies.by_variant_suite["<variant_id>/<suite_id>"].suite`, a
[`SuiteVerdict`](RECORD_FORMAT.md#suiteverdict). A failed verdict makes the run exit non-zero.
Its `criterion_aggregates` are the `SuiteVerdict`'s, so its metrics equal `run.json`'s.

### CriterionAggregate & ThresholdCheck

A suite verdict holds one [`CriterionAggregate`](RECORD_FORMAT.md#criterionaggregate) per
criterion: the flat `metrics` (for example `accuracy`, `macro_f1`, `precision.yes`,
`recall.yes`), and one [`ThresholdCheck`](RECORD_FORMAT.md#thresholdcheck) per
`suite_thresholds` entry, with the minimum, the actual value and whether it passed. See
[User Guide → Suite Thresholds](USER_GUIDE.md#suite-thresholds--classification-metrics).

---

## TokenUsage

The token buckets are in `trajectory.json`, under `extra.coder_eval.usage`: uncached input,
output, cache writes, cache reads and reasoning (a part of output). They are copied to
`execution.json` (`usage`). Each row copies all of them except reasoning, and adds
`total_tokens`. ATIF's own `final_metrics` holds its prompt, completion and cached totals, and
the total cost (`total_cost_usd`, the same value as `extra.coder_eval.cost.usd`, `null` when
nothing priced it). The cost bills each bucket at its own rate. A harness that does not
report a bucket leaves it `null`, not `0`. See
[Run-Limit Parity](agents/HARNESS_PARITY.md) for which harness reports which bucket.

## FinalStatus

The status of a replicate is not stored. It is derived from `execution.json` and the last line
of `grades.jsonl`, and `run.json` writes it on each row (`rows[].status`). The older
`task_results[].status` and `task.json` spell `MODEL_TURNS_EXHAUSTED` as `MAX_TURNS_EXHAUSTED`.

| Value | Category |
| --- | --- |
| `SUCCESS` | succeeded |
| `FAILURE` | failed |
| `TIMEOUT` | failed |
| `TOOL_CALLS_EXHAUSTED` | failed |
| `MODEL_TURNS_EXHAUSTED` | failed |
| `TOKEN_BUDGET_EXCEEDED` | failed |
| `COST_BUDGET_EXCEEDED` | failed |
| `ERROR` | error, or infra error when the provider, the sandbox or the framework failed |
| `BUILD_FAILED` | infra error when the sandbox failed (the usual case), else error |
| `NOT_GRADED` | ungraded |

> **Gotcha:** `BUILD_FAILED` is any failure to build the workspace: an image build, a setup
> step, an install, a clone, the plugins or a harness version check. It is never in failed.
> When the sandbox caused it, it is an infra error and leaves both sides of the pass rate; when
> the task caused it, it is an error and counts as a miss.

A task file that the plan refuses is an `ERROR` row with outcome `REFUSED`, category `error` and
error category `task_invalid`: nothing ran, and it counts as a miss.

`NOT_GRADED` comes from [`coder-eval execute`](USER_GUIDE.md#coder-eval-execute--run-without-grading),
from a replicate that has not run yet, or from a grade that could not be made (a judge outage, a
`run_command` that exited with its `ungraded_exit_code`; `grade.log` has the reason): the weighted
score is unmeasured, not `0.0`. It also comes from a dialog whose user simulator ended it before the
agent's first turn (outcome `ENDED_BEFORE_FIRST_TURN`): only the diagnostic criteria ran, and
`coder-eval evaluate` cannot give it a verdict. In a migrated run it also comes from a replicate that 0.12 wrote as
`FAILURE` with a `null` score, and for which no criterion ran: an interrupted `execute` of 0.12 left that status. A
crash, a timeout or a budget stop under `execute` still reports `ERROR`, `TIMEOUT` or the budget status.

`TOKEN_BUDGET_EXCEEDED` and `COST_BUDGET_EXCEEDED` come from the budget caps under
`run_limits:` (`max_input_tokens`, `max_output_tokens`, `max_total_tokens` and `max_usd`). See
[Task Definition Guide → Run Limits](TASK_DEFINITION_GUIDE.md#run-limits).

---

## Consumer gotchas at a glance

- In the typed records, a score that was not measured is `{"kind": "unmeasured"}`, never `0`. In
  the older keys (`task_results`, `pass_rate`, `task.json`, `suite.json`) it is `null`, except
  where 0.12.7 wrote `0.0`: the score of an unrunnable criterion, and the weighted score of a
  row that is not ungraded and has no measured score (a crash, a timeout, a budget stop, a build
  failure, a refusal). An ungraded row has a `null` weighted score, and a migrated row keeps the
  value of its old file, `null` included. A count or a cost that was not measured is `null`, never `0`. See
  [Unmeasured](GLOSSARY.md#unmeasured).
- `run.json.task_results` is the older flat shape; the typed rows are `run.json.rows`.
- `variant.json`, `experiment.json` and `suite.json` are 0.12.7 bridge views: read the tallies in
  `run.json`. When a variant or a suite has ungraded rows and no other row with a grade, its rate and
  its mean are `null`, also when `tasks_graded` or `rows_graded` is above 0 (a crash with no grade),
  and the `variant_results` of that variant have a `null` `weighted_score`. `tasks_measured` counts
  only the tasks with a grade on a row that is not ungraded, so it can be lower than 0.12.7's.
- The status is derived, not stored: read it from `run.json`, not from one record.
- `grades.jsonl` keeps every grading pass; the last line is the current one.
- `early_stop` presence is itself the "stopped early" signal.
- `total_cost_usd` is the whole bill (agent, checks and simulator); `agent_cost_usd` is the
  agent alone. `run_limits.max_usd` gates on the agent's spend, because check and simulator
  spend is not known while the agent runs.
- A cost of `null` means unpriced, not free, and any total is a floor while `cost_complete` is
  false. See [Missing cost is never fatal](#missing-cost-is-never-fatal).

## See also

- [Record Format](RECORD_FORMAT.md): every field of every record, generated from the models
- [User Guide → Output Structure](USER_GUIDE.md#output-structure) and
  [`coder-eval aggregate`](USER_GUIDE.md#cli-commands), which rebuilds `run.json`
- [A/B Experiments → Reading the Report](AB_EXPERIMENTS.md#reading-the-report)
- [Task Definition Guide](TASK_DEFINITION_GUIDE.md)
