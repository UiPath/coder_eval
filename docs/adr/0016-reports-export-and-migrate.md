# 0016. Reports, logs, export, `migrate` and the Evalboard bridge

## Context

A run is read by people and by programs that coder-eval does not own: the console, the pages and
JUnit, the App Insights dashboards, Harbor, and the Evalboard, `coder_eval_uipath` and user scripts
that read the 0.12.7 run layout (arch#reconstructing-0-12-7). Each reader must get the facts of the
records with no injected markup and no silent loss of a 0.12.7 fact.

## Decision

- <a id="telemetry-keeps-0-12-7-strings"></a>**Usage telemetry keeps the 0.12.7 strings.** It keeps
  the 0.12.7 connection string, `TELEMETRY_*` variable names, event names, dimensions and first-run
  notice, because the App Insights dashboards are keyed on them. `run` and `execute` send
  `CoderEval.Run.Start` once the task files expand, before the plan compiles; each replicate that a
  command executes or grades sends `CoderEval.Task.End` when it ends, through the `on_finished`
  hook (`pipeline/run.py::notify_finished`); every command sends `CoderEval.Cli.<name>` last. A task or variant id travels only
  as `cli/telemetry.py::hash_identifier`, the first 16 hex characters of its SHA-256, as in 0.12.7.
  A dimension that nobody measured is left out, so a row that never ran sends no `DurationMs`.
  `Run.Start` sends a `--type` that names no registered harness as `other`, because the plan has
  not checked that text yet.
- <a id="jinja2-renders-pages"></a>**Jinja2 renders the pages, and HTML is escaped everywhere.**
  Autoescape escapes every HTML value by default; no template uses `|safe`. No page loads an
  external resource. The only `href` built from record text is `RunStore.task_report_href(key)`,
  whose replicate directory refuses `..` and absolute parts.
- <a id="template-gets-typed-view"></a>**A template lays out a typed view and gets no number.** A
  view is a frozen dataclass of strings, booleans, tuples of them or nested views. The builder
  matches a `Score` and carries its text, so a template cannot show an unmeasured value as `0`.
- <a id="cross-model-turns-get-no"></a>**A turn count compared across models gets no p-value.**
  When two variants ran different models, the experiment's Assistant Turns row is labelled
  "(cross-model)" and its p-value is a dash, because a turn count measures how the model batches
  its tool calls, not the variant. A model is its `kernel/pricing.py::model_family`: the bare id
  without eight trailing digits after a dash. So a bare or Bedrock snapshot id and its bare alias are
  one model, and a variant with no recorded model compares with any. A provider-prefixed id
  (`anthropic/...`) keeps its prefix, and a Vertex `@date` id and an OpenAI `-YYYY-MM-DD` id keep
  their date, so none of them is one model with its bare alias.
- <a id="variant-id-untrusted-text"></a>**A variant id is untrusted text.** It reaches the file
  system only through `variant_dir` (traversal, separator and containment checks), HTML only through
  autoescape, and Markdown only through the `cell` filter. `write_plan` refuses, in any case, a
  variant id that names a run-root file, a task id whose first segment names a variant file, and a
  task id with a later segment that names `suite.json`, because APFS and NTFS ignore case.
- <a id="refused-option-exits-2"></a>**A refused option exits 2, and its message names the
  choices.** Each `--format` value set is one `StrEnum`, and a refused combination is a
  `typer.BadParameter`. So a script tells a usage error from a failed row (exit 1).
- <a id="one-epilogue-names-why"></a>**One epilogue names why a run did not pass.** `run`, `execute`
  and `evaluate` end in `cli/summary.py::finish`, whose exit line reads `RunResult.exit_reasons()`,
  the one source of the exit code. A suite gate is an exit reason for `run` only: `execute` grades
  nothing, and `evaluate` can grade a subset of the rows.
- <a id="colour-added-after-redaction"></a>**Colour is added after redaction.**
  `cli/console.py::ConsoleFormatter` redacts the formatted line first (ADR
  0009#every-log-line-terminal) and colours it after, so an ANSI code never splits a secret.
- <a id="bridge-writes-0-12"></a>**The bridge writes the 0.12.7 `run.json` keys beside the index.**
  `reports/publish.py::publish` writes the 0.12.7 header keys and `task_results` through
  `RunStore.write_index(index, extra=…)`, which refuses an extra key that is a `RunIndex` field. No
  module of `coder_eval` reads the bridge keys back, so the bridge is separable. Its counters and
  rates are the 0.12.7 formula: `pipeline/legacy/bridge.py::legacy_tally` rolls the rows up with
  each row's 0.12.7 category (`report_bucket(status, boundary=None)`), so an `infra_error` row
  counts in `tasks_error` and in the `tasks_graded` denominator, and `tasks_run` is
  `tasks_succeeded + tasks_failed + tasks_error + tasks_not_graded`.
- <a id="bridge-takes-versions-one"></a>**The bridge takes the versions from one record and writes a
  `task.json` per replicate.** `environment_info` and `framework_version` come from the first row in
  plan order whose execution recorded any version; when no row did, from the first row that has an
  outcome. `publish` still reads each replicate once.
- <a id="bridge-writes-0-12-rollups"></a>**The bridge writes the 0.12.7 `experiment.json`,
  `variant.json` and `suite.json` as views of the index.** `reports/publish.py::publish` writes
  them after `run.json`, through `RunStore`, from `pipeline/legacy/rollups.py::legacy_rollups` over
  the index, the plan and the last grades: `experiment.json` at the run's root, `variant.json` in
  each variant's folder, and `suite.json` in `<variant>/<suite>/` for each (variant, suite) tally.
  Each count, rate and mean is the 0.12.7 formula over the rows, and a row's old category is its
  status's (`report_bucket(status, boundary=None)`), so an `infra_error` row counts as `error`. A
  suite's `criterion_aggregates` are the stored `SuiteVerdict`'s, with `per_label` and `confusion`
  moved into `details`, so `suite.json` and `run.json` show the same metrics. A gated suite with no
  measured row has `passed: false` in `suite.json`, as 0.12 wrote it, and `run.json` carries the
  reason. No module of `coder_eval` reads these files back.
- <a id="task-json-cap-names"></a>**`task.json` names each cap as the 0.12.7 CLI does.**
  `task_json_view` and the bridge row write `FinalStatus.MODEL_TURNS_EXHAUSTED` as
  `MAX_TURNS_EXHAUSTED` and `TOOL_CALLS_EXHAUSTED` as itself.
- <a id="migrate-converts-0-12"></a>**`migrate` converts a run in the 0.12.7 record shape, and
  refuses a run in the current layout.** It converts a run that 0.11.5 to 0.12.20 write: the 0.12.7 record shape,
  plus the keys that `migrate-drops-unset-0-12-keys` drops. A turn's `provider_errors` (0.12.8 and
  later) is not carried, and neither are a row's `error_phase`, `error_history` and `record_kind`
  (0.12.17 and later): an `ERROR` row migrates as `CRASHED`, also when 0.12 recorded that its
  grading failed. A dataset row keeps its `row_id` and `suite_id`, so a migrated suite has
  its verdict and its `suite.json`. A row of a kind whose extra is not
  installed is quarantined as a `ValidationError`, and the warning names the extra, so install the
  extra and migrate again. It refuses, with exit 2 and nothing
  written, a directory that holds `plan.json` (a bridged run in the current layout has `task.json` files too), and a
  destination that is inside the old run or not empty. A quarantined row or a skipped duplicate
  makes it exit 1.
- <a id="migrate-drops-retired-key"></a>**`migrate` drops a 0.12 key that no current field holds, and
  renames nothing.** `normalise_legacy` drops `pipeline/legacy/reader.py::RETIRED_KEYS`, because a
  current model forbids the extra key. The cap names are facts: `MAX_TURNS_EXHAUSTED` and
  `max_turns_exhausted` read as `Outcome.MODEL_TURN_CAP`, and a scripted dialog's
  `script_exhausted` (0.12.17 and later) reads as `max_turns`, as ADR 0015#scripted-dialog-sends-turns records it.
- <a id="migrate-drops-unset-0-12-keys"></a>**`migrate` drops a 0.12 key that holds its
  default, and quarantines a row that sets one, except a key dropped at any value.** `without_unset_legacy_keys` drops
  `pipeline/legacy/reader.py::UNSET_LEGACY_KEYS` from `sandbox.docker`, and from the resolved
  task's `agent` and each criterion's `agent` the keys that the block's config class declares in
  `legacy_unset_keys`, each at its 0.12 default or, where the default is `...`, at any value
  (`BaseAgentConfig` for an agent with no `type`). The
  registry refuses a config class that declares a key that is one of its fields or has no
  `removed_keys` hint. A kind's own agent keys live on its config; the keys of a core block and the
  keys dropped from every record stay in `pipeline/legacy`. A block whose `type` has no installed
  config class keeps every key, and the row quarantines with the warning that names the extra. A set
  value of a key whose default is not `...`, and a value in `UNHELD_LEGACY_VALUES`, quarantine the row
  with a reason that names the key and not its value: the current records have no field to hold what the old agent
  was given. The lineage and the recorded contract keep the keys, because no model refuses them
  there.
- <a id="migrated-judge-route-recorded"></a>**A migrated judge route is the recorded one.**
  `eval_routing` picks the kind, because it is what ran. A `litellm` route keeps only the
  allow-listed `params` keys; its `env_params` come from an untrusted record and read this host's
  values at `evaluate` time. No backend is picked from this host's settings.
- <a id="migrated-transcript-link-names"></a>**A migrated transcript link names the migrated file.**
  `migrate` rewrites every `JudgeDetail.transcript_file` that names a moved transcript. It redacts
  the text before it parses it, because the store's YAML can escape or join the characters around a
  secret.

## Alternatives rejected

- **New telemetry event names and dimensions.** They blank the App Insights dashboards.
- **Every `Task.End` at the end of the command.** The OpenTelemetry batch queue holds 2,048 records
  and drops the rest, and a nightly run has more replicates than that.
- **f-string page builders with a hand `_esc` at each value site.** One missed call is an XSS.
- **A native reader of the current layout in the Evalboard instead of the bridge.** It is a large rewrite of another
  repository.
- **A `tasks_infra_error` key in the bridge header.** The 0.12.7 readers do not know it, so their
  counters still do not add up.
- **`migrate` drops the 0.12.5–0.12.19 keys whatever their value.** A context window or an egress
  allowlist changed what the agent could do; dropping a set value loses that fact.
- **The current models get fields for the 0.12.5–0.12.19 keys.** No harness or driver applies them.
- **`migrate` resolves the judge route from this host's settings.** It would grade with another
  judge than the one that ran.
- **The readers outside coder-eval move to the `run.json` tallies first.** The skills activation
  gate, `skill-compare`, the smoke workflows and `coder_eval_uipath`'s `eval_runner` would each
  change while they still pin 0.12.16.

## Consequences

- `run.json` holds each row twice while the bridge is on; a reader that validates `run.json` drops
  the bridge keys first.
- A migrated run is as sensitive as its source: this host's redactor knows only this host's values,
  and the workspace is a byte copy (ADR 0009#one-chokepoint-runstore-redacts).
- A run holds `experiment.json` beside `run.json`, a `variant.json` in each variant's folder and a
  `suite.json` in each (variant, suite) folder while the bridge is on, and they go with it.
- 0.12.x `coder-eval report` cannot open a run of 0.20 or later: its loader reads a root `experiment.json`
  before `run.md`, as a run summary, and refuses the roll-up. The bridge writes no
  `experiment.md`; such a run is read with the current `report`.
