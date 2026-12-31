# 0032. Criterion packages

## Context

A package outside the core grades with its own criterion type. The core must validate, run, price
and store that criterion, and it must not name the type. ADR 0013 holds what a criterion's verdict
means, and ADR 0003 holds the entry-point groups.

## Decision

- <a id="check-books-own-spend"></a>**A check books its own paid calls on its result.**
  `CriterionResult` holds `usage` and `cost` for every type, and the row sums the costs. A model
  whose check calls a paid model says so in `makes_paid_calls`; `check_one` refuses a spend from any
  other model, because a dialog that checks between turns would call an incomplete total complete.
- <a id="plugin-detail-is-opaque"></a>**A plugin's own result data is `PluginDetail`, which the core
  stores and does not read.** Its `data` is a JSON object with no NaN and no infinity, so a grade
  line reads without the package that wrote it.
- <a id="criterion-states-own-facts"></a>**A criterion type states its own facts, and no core table
  names a type that a plugin owns.** The model's `host_files` names each host file that its check
  reads, and `plan` guards each one as grading material (ADR 0014#build-context-template-material). The model's
  `end_of_dialog_only` gives the reason why its check cannot run between dialog turns, and `plan`
  refuses the task with it. The entry's `export_refusal` gives the reason why a Harbor export cannot
  grade the type. The export also refuses a plugin's type whose `extra` is not one of coder-eval's,
  because it installs only those.
- <a id="criterion-union-is-open"></a>**A plugin's criterion model joins the `SuccessCriterion`
  union when the registry loads** (`grading/registry.py::load_criteria`,
  `schema/inputs/criteria/plugins.py::OpenCriterion`). An unknown type is refused at load. A stored
  run, its grade lines included, needs the package of each type it uses, as it needs the harness
  package of its kind. A plugin cannot register a removed type or an old alias: the task loader
  rewrites or refuses that name before the union reads it. Its model refuses an unknown key and
  has no alias, because a plan is read again by field name.
- <a id="broken-package-refuses-its-type"></a>**A criterion package that does not load is a WARNING, and
  its type is refused where a task or a stored run uses it, with the reason**
  (`grading/registry.py::load_criteria`). A run that does not use the type does not need the package.
  Two packages that claim one type, or a package that claims a built-in type, stop the load: the type
  would have two meanings.
- <a id="unread-grade-refuses-run"></a>**A whole grade line that does not read refuses the run, before
  a command writes or pays** (`RunStore.check_grades`). The criterion type is not installed, or an
  installed model refuses the line. A skipped line would make an earlier verdict the current one. A torn
  line holds no verdict, so it only quarantines its row (ADR 0004#record-does-not-parse).
- <a id="host-copy-uses-environment"></a>**A checker that grades a host copy gets the `Environment`,
  as `Evidence.host_env`.** It has no path containment. A plugin is installed code that runs on the
  host, so a narrower port would protect nothing from it. Each other checker reads the `Workspace`.
- <a id="plugin-judge-derives-model"></a>**A plugin's check runs an agent judge through
  `run_agent_judge`, and its model derives from `AgentJudgeCriterion`.** The base type is how `plan`
  knows that the check runs a judge: it resolves the judge's route, checks its kind and tools, and
  measures the reference against its limits.
- <a id="plugin-reads-raw-verdict"></a>**A plugin reads the judge's verdict with the reference text in
  it through `on_verdict`; the result and the transcript never hold that text.** The removal matches
  whole reference lines, so it can change a finding that a check must parse. The plugin is
  installed code that can read the reference itself, so the callback shows it nothing new.

## Alternatives rejected

- **An open union of plugin detail models.** A grade line would need the package that wrote it.
- **A union rebuilt at load.** Each model that holds the union must be rebuilt too.
- **A `type: plugin` wrapper.** A type that moves out of the core changes its YAML.
- **One registry for all types.** The built-in types lose their JSON Schema.
- **A judge function that takes a prompt, tools and hooks, for any criterion.** `plan` would not know
  that the check runs a judge, so it would give no route and check no reference.
- **A criterion field that stops the removal.** The task would then store the reference in the grade
  and the transcript.
- **An enum of what a type needs in the Harbor verifier.** Only one value refuses an export, so the
  enum says no more than a reason does.

## Consequences

- A new fact about a criterion type is a member of its model or of its entry, not a row of a table.
