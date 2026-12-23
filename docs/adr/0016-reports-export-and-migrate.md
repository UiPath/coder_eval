# 0016. Reports, telemetry and exit codes

## Context

A run is read by people and by programs that coder-eval does not own: the console, the pages and
JUnit, the App Insights dashboards and Harbor. Each reader must get the facts of the records with no
injected markup. ADR 0030 holds the 0.12.7 files that a run writes and `migrate` reads.

## Decision

- <a id="telemetry-keeps-0-12-7-strings"></a>**Usage telemetry keeps the 0.12.7 strings.** It keeps
  the 0.12.7 connection string, `TELEMETRY_*` variable names, event names, dimensions and first-run
  notice, because the App Insights dashboards are keyed on them. A task or variant id travels only
  as `cli/telemetry.py::hash_identifier`, the first 16 hex characters of its SHA-256, as in 0.12.7.
  A dimension that nobody measured is left out.
- <a id="jinja2-renders-pages"></a>**Jinja2 renders the pages, and HTML is escaped everywhere.**
  Autoescape escapes every HTML value by default; no template uses `|safe`. No page loads an
  external resource. The only `href` built from record text is `RunStore.task_report_href(key)`,
  whose replicate directory refuses `..` and absolute parts.
- <a id="template-gets-typed-view"></a>**A template lays out a typed view and gets no number.** A
  view is a frozen dataclass of strings, booleans, tuples of them or nested views. The builder
  matches a `Score` and carries its text, so a template cannot show an unmeasured value as `0`.
- <a id="cross-model-turns-get-no"></a>**A turn count compared across models gets no p-value.** When
  two variants ran different models, the experiment's Assistant Turns row is labelled
  "(cross-model)" and its p-value is a dash, because a turn count measures how the model batches its
  tool calls, not the variant. A model is its `kernel/pricing.py::model_family`, so a bare or
  Bedrock snapshot id and its bare alias are one model. A variant with no recorded model compares
  with any.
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

## Alternatives rejected

- **New telemetry event names and dimensions.** They blank the App Insights dashboards.
- **Every `Task.End` at the end of the command.** The OpenTelemetry batch queue holds 2,048 records
  and drops the rest, and a nightly run has more replicates than that.
- **f-string page builders with a hand `_esc` at each value site.** One missed call is an XSS.

## Consequences

- A new value on a page is a field of its typed view, and a new value in a Markdown cell goes
  through the `cell` filter.
