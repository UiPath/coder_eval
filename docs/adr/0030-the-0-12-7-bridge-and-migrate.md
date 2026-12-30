# 0030. The 0.12.7 bridge and `migrate`

## Context

The Evalboard, `coder_eval_uipath` and user scripts read the 0.12.7 run layout
(arch#reconstructing-0-12-7), so a run writes the 0.12.7 files beside its records. `migrate` reads a
0.12 run into the current records. Neither may lose a 0.12.7 fact silently.

## Decision

- <a id="bridge-writes-0-12"></a>**The bridge writes the 0.12.7 `run.json` keys beside the index.**
  `reports/publish.py::publish` writes the 0.12.7 header keys and `task_results` through
  `RunStore.write_index(index, extra=…)`, which refuses an extra key that is a `RunIndex` field. No
  module of `coder_eval` reads the bridge keys back, so the bridge is separable. Its counters and
  rates are the 0.12.7 formula (`pipeline/legacy/bridge.py::legacy_tally`), so an `infra_error` row
  counts in `tasks_error` and in the `tasks_graded` denominator. The old score keys give the
  `weighted_score` that 0.12.7 wrote, a 0.0 for a crash included
  (`pipeline/legacy/compat_values.py::legacy_weighted_score`); the typed row keeps the score
  unmeasured.
- <a id="bridge-writes-0-12-rollups"></a>**The bridge writes the 0.12.7 `experiment.json`,
  `variant.json` and `suite.json` as views of the index.** `reports/publish.py::publish` writes them
  after `run.json`, through `RunStore`, from `pipeline/legacy/rollups.py::legacy_rollups` over the
  index, the plan and the last grades. Each count, rate and mean is the 0.12.7 formula over the
  rows, except the measured evidence (ADR 0030#bridge-rollups-measure-as-run-json). A suite's
  `criterion_aggregates` are the stored `SuiteVerdict`'s, with `per_label` and `confusion` moved
  into `details`, so `suite.json` and `run.json` show the same metrics. A gated suite with no
  measured row has `passed: false` in `suite.json`, as 0.12 wrote it, and `run.json` carries the
  reason. No module of `coder_eval` reads these files back.
- <a id="bridge-rollups-measure-as-run-json"></a>**The bridge roll-ups take the measured evidence of
  the bridge `run.json` keys.** A row is evidence when it is not ungraded and has a grade
  (`pipeline/legacy/bridge.py::legacy_tally`). A 0.0 that the bridge writes for a crash with no
  grade is not evidence. When the rows of a variant or a suite include ungraded rows and no
  evidence, it has no rate and no mean, and the variant's entries have no score. A task that two or
  more variants ran, with no evidence in any, is a tie; a task of one variant keeps the 0.12.7
  values. `tasks_measured` counts the tasks that have evidence.
- <a id="migrate-converts-0-12"></a>**`migrate` converts a run in the 0.12.7 record shape, and
  refuses a run in the current layout.** It converts a run that 0.11.5 to 0.12.20 write, without the
  keys that ADR 0030#migrate-drops-unset-0-12-keys drops. It does not carry the 0.12 error phase, so
  an `ERROR` row migrates as `CRASHED`, also when its grading failed. A dataset row keeps its
  `row_id` and `suite_id`, so a migrated suite has its verdict and its `suite.json`. A row whose
  kind or criterion type is not installed is quarantined, and the warning names it. It refuses, with
  nothing written, a directory that holds `plan.json` (a bridged run has `task.json` files too), and
  a destination that is inside the old run or not empty.
- <a id="migrate-invents-no-grade"></a>**`migrate` gives no grade to a replicate that 0.12 did not
  grade** (`pipeline/legacy/reader.py::_was_graded`). A grade is evidence in each rate, so a grade
  there shows a 0.0 pass rate for a run that nobody graded. Such a replicate is `NOT_GRADED`, or its
  old score is `null` and no criterion ran: a crash, a timeout or a budget stop of an `execute` run,
  or a replicate that 0.12 could not start. The `not_evaluated` results of such a timeout are not
  migrated. An interrupted `execute` replicate, which 0.12 wrote as `FAILURE`, migrates as
  `NOT_GRADED`. The bridge still writes the old `null` score
  (`pipeline/legacy/compat_values.py::legacy_weighted_score`), which it knows by the absent error
  boundary (ADR 0006#boundary-none-only-migrated).
- <a id="migrate-drops-retired-key"></a>**`migrate` drops a 0.12 key that no current field holds,
  and renames nothing.** `normalise_legacy` drops `pipeline/legacy/reader.py::RETIRED_KEYS`, because
  a current model forbids the extra key. The cap names are facts: `MAX_TURNS_EXHAUSTED` and
  `max_turns_exhausted` read as `Outcome.MODEL_TURN_CAP`, and a scripted dialog's `script_exhausted`
  (0.12.17 and later) reads as `max_turns`, as ADR 0015#scripted-dialog-sends-turns records it.
- <a id="migrate-drops-unset-0-12-keys"></a>**`migrate` drops a 0.12 key that holds its default, and
  quarantines a row that sets one, except a key dropped at any value.** A set value changed what the
  old agent could do, and the current records have no field to hold it; the quarantine reason names
  the key and not its value. `pipeline/legacy/reader.py::without_unset_legacy_keys` holds the rule.
  A core block's keys are in `UNSET_LEGACY_KEYS`, and a kind's own agent keys are its config class's
  `legacy_unset_keys`. A value in `UNHELD_LEGACY_VALUES` quarantines the row too. A block whose
  `type` has no installed config class keeps every key, and the row quarantines with the warning
  that names the extra.
- <a id="migrated-judge-route-recorded"></a>**A migrated judge route is the recorded one.**
  `eval_routing` picks the kind, because it is what ran. A `litellm` route keeps only the
  allow-listed `params` keys; its `env_params` come from an untrusted record and read this host's
  values at `evaluate` time. No backend is picked from this host's settings.
- <a id="migrated-transcript-link-names"></a>**A migrated transcript link names the migrated file.**
  `migrate` rewrites every `JudgeDetail.transcript_file` that names a moved transcript. It redacts
  the text before it parses it, because the store's YAML can escape or join the characters around a
  secret.

## Alternatives rejected

- **A native reader of the current layout in the Evalboard instead of the bridge.** It is a large
  rewrite of another repository.
- **A `tasks_infra_error` key in the bridge header.** The 0.12.7 readers do not know it, so their
  counters still do not add up.
- **The readers outside coder-eval move to the `run.json` tallies first.** The skills activation
  gate, `skill-compare`, the smoke workflows and `coder_eval_uipath`'s `eval_runner` would each
  change while they still pin 0.12.16.
- **`migrate` drops the 0.12.5–0.12.19 keys whatever their value.** A context window or an egress
  allowlist changed what the agent could do; dropping a set value loses that fact.
- **The current models get fields for the 0.12.5–0.12.19 keys.** No harness or driver applies them.
- **The bridge roll-ups keep the 0.12.7 evidence, a score that is not `null`.** A crash with no grade
  then makes a set measured in `experiment.json` and `suite.json` and not in the bridge `run.json`
  keys of the same run.
- **`migrate` resolves the judge route from this host's settings.** It would grade with another
  judge than the one that ran.

## Consequences

- `run.json` holds each row twice while the bridge is on; a reader that validates `run.json` drops
  the bridge keys first.
- A migrated run is as sensitive as its source: this host's redactor knows only this host's values,
  and the workspace is a byte copy (ADR 0009#one-chokepoint-runstore-redacts).
