# coder-eval: the architecture

- **Scope:** coder-eval, the Python system. The Evalboard is out of scope: it reads the
  record format of arch#record-format-atif-superset and nothing else.

<a id="contract-design-keeps"></a>

## The contract this design keeps

Fixed, by decision:

1. **The CLI.** `run`, `execute`, `plan`, `evaluate`, `report`, `aggregate`, `export` and
   `harbor reward`. Each option of 0.12.7 has its 0.12.7 meaning, or it is refused with its
   replacement (arch#cli-compatibility-map).
2. **The input files.** Task YAML (`TaskDefinition`), experiment YAML (`ExperimentDefinition`),
   datasets (inline rows and JSONL), templates, references, plugins, recorded CLIs, simulation
   blocks, `checker_context` and every criterion `type:` name. A task that validates on 0.12.7
   validates on the current version, unless it uses a key or a criterion type that the current
   version removed. Such a task is refused at load, and where a replacement exists, the message
   names it. The removed keys and criterion types are the rows of
   [Appendix D](#values-experiments). A `run_command` `timeout` below 1 is refused too: it could
   never pass on 0.12.7.
3. **Config resolution.** Five layers (`default.yaml`, experiment defaults, task, variant, CLI);
   `by_type` sub-layers selected by the final kind; per-field merge strategies (the type
   default, `AppendField` for a list that concatenates) with the unification invariant;
   `-D path=value` validated against the resolved schema, with did-you-mean; `--model` and
   `--driver` as aliases (a collision with `-D` is an error), and `--type` as a flag that an
   explicit `-D agent.type` beats; lineage per field; prompt mutations; dataset fan-out
   before variant resolution; replicates.
4. **The harnesses.** `claude-code`, `codex`, `antigravity`, `opencode`, `pi`, `grok-build`,
   `freehand`, `none`, and any harness that registers through the SPI. `HarnessContract` with
   two-valued `Enforcement`, `permission_modes`, a total `ToolNameMap`, `usage_granularity`,
   `timing_basis` and `reports_cost`; `plan` rejects a field that a harness cannot honor. **Claude
   Code runs the Claude Agent SDK in its session adapter**, inside the environment, with the full
   `sdk_options` pass-through (every `ClaudeAgentOptions` field the framework does not own; `hooks`
   and `can_use_tool` are framework-owned and refused), `claude_settings`, `setting_sources` and the
   judge's verdict tool, relayed to the host. arch#six-built-ins-two says how this agrees with
   arch#rule-policy-host-processes.
5. **The kernel guarantees:** one event writer; `TurnOutcome`; `TurnMonitor` as the one owner
   of caps and budgets, latching mid-turn; one `price_turn`; the four token buckets with exact
   reconciliation; one timing subtraction seam; `None` for unmeasured; the live-verdict
   contract with fired-only gating; `coder_eval.spi` with `SPI_VERSION`; `coder_eval.testing`.
6. **The integrations:** the Docker driver with task Dockerfiles and the runtime kit; Harbor
   export, `CoderEvalAgent` and `reward.json`; JUnit; per-run and per-replicate HTML reports;
   the Claude Code plugin skills, which read the run directory
   (arch#record-format-atif-superset).
7. **Every grading capability of 0.12.7:** all fifteen criterion `type:` names, `uipath_eval`
   behind the `[uipath]` extra included; the similarity scorers of `reference_comparison` (AST
   and token similarity, `grading/scoring.py`; not complexity,
   ADR 0013#reference-comparison-two-scorers); per-criterion `aggregate()` with
   classification precision, recall and F1 under suite thresholds; the experiment statistics
   (`grading/stats.py`: Welch test, best variant, tie, spread, per-replicate scores); the soft
   targets `expected_tool_calls` and `expected_turns` with their one-shot warning and report
   badge; the LiteLLM actual-cost join keyed by a per-execution nonce in one `x-ce-cost` header
   (the pure join, its wire contract, the proxy callback, the nonce, the header and the call
   site); the post-failure diagnostic judge; judge transcripts; the mixed
   `evaluate <edited task.yaml> <run_dir>` form, which grades a paid run with new criteria.
8. **Windows hosts: every shipped module imports, and the `windows` job runs the unit suite
   (`make test-windows`)** (ADR 0027#shipped-modules-import-everywhere,
   ADR 0027#windows-job-runs-passing). `plan` refuses the docker driver on Windows
   (ADR 0010#docker-needs-a-posix). `windows-smoke` runs `hello_date` with Claude on Windows
   (ADR 0027#windows-smoke-runs-hello).

Not fixed: every internal module boundary, the process model and the on-disk records, which are
an ATIF superset and two small records (arch#record-format-atif-superset).

<a id="seven-rules-shape-every"></a>

## Seven rules that shape every layer

1. <a id="rule-boundary-type"></a>**A boundary is a type.** Execute and grade are `Execution`
   and `Grade`. Host and environment are the `Environment` protocol. Written and derived are
   `RunStore` and a pure function. No mode flag selects a code path.
2. <a id="rule-one-writer-per"></a>**One writer per fact.** Each fact on disk has one module
   that writes it, once, atomically. Every other module reads it.
3. <a id="rule-raw-stream-truth"></a>**The raw stream is the truth; the trajectory is
   derived.** Every byte that a harness writes to a pipe that the runner owns, and every byte
   that the host writes back, is stored unfiltered with a host receive stamp; the one exception
   is a credentials message, which is never stored (ADR 0009#cli-credentials-first-stdin-line). Where the vendor
   SDK owns the process (Codex, Antigravity), the stored item is the SDK's notification,
   serialised, and the stream names the SDK version, without which a replay refuses to run. The
   trajectory, the tallies and the reports are pure functions of the stored items, so a newer
   decoder derives them again. `execution.json` folds the runner lines and the execute-time
   facts that the stream does not carry (identity, the environment and its versions, the
   harness requested), which `rederive` takes from the stored record. A directory grade and a
   failed build have no stream and are not derived again.
4. <a id="rule-harness-decoder"></a>**A harness is a decoder.** It gives a contract, a launch
   builder and a pure `decode(item) -> facts`. An item is a raw line (`raw_kind: cli_line`, on
   the CLI harnesses and Claude Code) or a serialised SDK notification
   (`raw_kind: sdk_message`, on Codex and Antigravity). The kernel owns the process handle, the
   clock, the reducer, the caps, the retries and the record. A new CLI harness is about 400
   code lines and a fixture corpus; an SDK harness is 1.5 to 3 times that.
5. <a id="rule-policy-host-processes"></a>**Policy on the host, processes in the
   environment.** One coder-eval process per run holds every decision: the decoder, the
   monitor, the caps, the deadline and the record. An environment runs processes and returns
   bytes. Every vendor SDK runs in its session adapter in the environment
   (arch#turnrunner-kernel-owns-turn, ADR 0021#host-keeps-every-decision). The adapter is the
   only coder-eval code there: the standard-library launcher `coder_eval_adapter`, which R16
   keeps free of every other coder-eval import (ADR 0021#one-adapter-per-replicate).
6. <a id="rule-grading-material-never"></a>**Grading material never enters the agent's
   environment.** The criteria, the reference and the dataset row stay on the host until the
   grade phase, which starts only after the agent's process tree is reaped and the environment
   swept (arch#two-environments-per-task). The task directory never enters an environment
   (ADR 0011#task-directory-never-staged). `grade_isolation: fresh` is the
   opt-in to a new container from `restored()`. The boundary protects the grading material,
   not the environment's toolchain; the same section says what the grade trusts and records.
7. <a id="rule-honored-one-meaning"></a>**Honored with one meaning, or rejected at `plan`.**
   A setting is enforced with its documented meaning, or the plan fails
   (ADR 0014#setting-honoured-meaning-refused). Two classes are warned about, not refused: a
   `sandbox.limits` field that nothing applies (ADR 0014#field-corpus-sets-warned) and, outside
   `--strict`, the inputs that the lenient drop ignores and records in `TaskPlan.ignored`
   (ADR 0014#lenient-mode-default-strict). Nothing else is accepted and ignored. What the
   harness *applied* is read back and recorded beside what was *requested*.

<a id="system-one-picture"></a>

## The system in one picture

```
 task.yaml · experiment.yaml · datasets · -D
        │
        ▼
 resolve.compile_plan      pure, one pass: every refusal, the harness preflight
        │
        ▼
 Plan (frozen) ───────────────────────────────► plan.json (resume key, lineage, digests)
        │
        ▼
 pipeline.run              per TaskPlan: store.status(key) → skip | grade | execute + grade
   │ execute()                               │ grade()
   ▼                                         ▼
 Environment: workspace, pre_run         the same Environment after reap and sweep
 TurnRunner: launch → decode →           (or a fresh one): material copied in
   TurnReducer + TurnMonitor → reap      → checkers → grade_suite → post_run
   │                                         │
   ▼                                         ▼
 stream.jsonl → trajectory.json, execution.json     grades.jsonl
        │        RunStore: the only writer; rows.jsonl → run.json
        ▼
 reports: run.md · junit.xml · html · harbor        (renderers only format)
```

The layers point down only, from `schema` to `cli` (ADR 0002#layers-point-down). The
`Layers point down` contract of `[tool.importlinter]` in `pyproject.toml` holds the order, and
`CLAUDE.md` writes it out.

<a id="package-layout"></a>

## Package layout

`src/coder_eval/` holds `__init__.py`, `spi.py` and `testing/` at its root, and one package per
layer, in the order of the layer contract:

- `schema/`: the input models, the record models (arch#records) and the JSON Schema export.
- `kernel/`: the facts, the stored-line readers, the reducer, the monitor, pricing, timing,
  errors, retry, entry points, the fence, digests and `cancel`; the ports (`Workspace`,
  `LiveVerdict`, `Completion`); `llm/`, the LLM client that the judge and the simulator share.
- `env/`: the `Environment` protocol, the tempdir and docker drivers, the workspace builder,
  the `Workspace` implementation, the recorder shim and HOME.
- `harness/`: the harness bases, `TurnRunner` and the adapter session, `DialogDriver`,
  `UserSimulator` and replay.
- `grading/`: the criterion registry, the checkers, the judges, the suite verdict and the
  `LiveVerdict` implementations. The agent judge runs a `TurnRunner`, a downward import.
- `resolve/`: load, dataset fan-out, mutations, the merge, `-D`, the checks, plugin staging
  and `compile_plan`.
- `pipeline/`: the phases, `RunStore`, resume and the run loop; `legacy/` holds the 0.12.7
  shapes that `migrate` and the Evalboard bridge read; a kind's own 0.12 agent keys are on its
  config class (`legacy_unset_keys`).
- `reports/`: `run.md`, JUnit, HTML, and the Harbor packager and reward.
- `cli/`: the Typer signatures and what the commands print.

`testing/` is the test kit; no core module imports it or the SPI. Beside the package:
`src/coder_eval_adapter/` (the session adapter's launcher and protocol, standard library only);
`harnesses/` (the eight built-in harnesses as SPI packages); `vendors/uipath/` and
`vendors/harbor/`; `tools/` (generators and the LiteLLM proxy with
its callback in `tools/litellm_proxy/`).

`coder_eval` imports no vendor SDK (ADR 0020#vendor-sdk-imported-only); each SDK harness package
depends on its SDK. The root distribution `coder-eval` ships `coder_eval` and `coder_eval_adapter`
and pins `coder-eval-none` and `coder-eval-claude` with `==`. Each other harness is the extra
named after its kind; `[all]` installs every harness extra and `[uipath]`; the other extras are
`[litellm]` and `[harbor]` (ADR 0002#harness-extra-named-kind,
ADR 0002#extra-optional-task-needs). UiPath runtime code is one package, `coder_eval_uipath`, the
`uipath_eval` model included. The core holds only the UiPath names in the settings and the
passthrough defaults (arch#uipath).

Every command that reads the records of a run (`report`, `evaluate`, `aggregate`, a resumed `run`
or `execute`, the Harbor reward) needs the extra of the run's kind and the package of each criterion
type that the run uses, and its error names the missing one. `migrate` quarantines a 0.12 replicate
that needs a missing one and logs it: install the package and migrate again.

The size budget limits each module, class and function (ADR 0020#size-budget-module-limit;
arch#values-lint).

<a id="record-format-atif-superset"></a>

## The record format: an ATIF superset

The trajectory is Harbor's Agent Trajectory Interchange Format v1, and what ATIF lacks goes
under one typed key, `extra.coder_eval`, at each level (ADR 0004#trajectory-is-atif). Any ATIF
reader reads a coder-eval trajectory. [RECORD_FORMAT.md](../RECORD_FORMAT.md), generated from
the models, gives every field and the minor version written.

<a id="files"></a>**The run directory.** `runs/<run_id>/` holds `plan.json` (written once),
`rows.jsonl`, `run.json` and the renderings. A replicate directory, `<variant>/<task>/<NN>/`,
holds four records (ADR 0004#replicate-writes-four-records), the logs, `artifacts/` (the
workspace) and `judge/` transcripts. `grades.jsonl` gets one `Grade` per grade; the last line
is the verdict. Every JSON record carries `schema_version` (ADR 0004#every-json-record-carries).

<a id="records"></a>**The record models** live in `schema/records/`.
Each is frozen, and an unmeasured value is `None` or
`Unmeasured`, never `0`. A record that does not parse quarantines its row
(ADR 0004#record-does-not-parse), but a whole grade line that does not read refuses the run
(ADR 0032#unread-grade-refuses-run).

<a id="stream-jsonl"></a>**`stream.jsonl`** holds every raw item in order, with `t`, `turn`,
`attempt` and a closed `src` set (ADR 0004#src-set-closed). `stream_opened` is the first line
and names the `raw_kind` (ADR 0004#replay-rederive-read-stream).
Each runner decision and observation is a line in the same file
(ADR 0004#replicate-writes-four-records). A `follow` line holds one record of a followed file and
its `stream` name (ADR 0026#followed-line-src-follow). The stream is redacted at write
(ADR 0004#stream-redacted-write-kept).

<a id="trajectory-json-atif-coder"></a>**`trajectory.json`** is the reducer's fold of the harness
lines: the steps, plus the harness, the requested and applied settings, the usage buckets, the
reconciliation, the cost with its source, and one entry per attempt. Its token and timing
identities hold exactly (ADR 0005#end-turn-checks-both).

<a id="execution-json"></a>**`execution.json`** is `pipeline/fold.py::fold_execution` of the
runner lines plus the execute-time facts: the outcome, the error, the environment and its
versions, the harness, the `pre_run` and `post_run` results, the early stop and the dialog.

<a id="failure-boundaries"></a>**Failure boundaries.** Every error names its boundary
(ADR 0006#every-error-names-boundary). `kernel/errors.py::BOUNDARY_FOR_CATEGORY` gives a
category's boundary, and a raise site that knows more passes `boundary=`.

<a id="status-derived-never-stored"></a>**Status is derived, never stored.** `schema/status.py`
is the one function from the execution and the grades to a status and its category
(ADR 0006#status-derived-one-function).

<a id="run-json"></a>**`run.json`** is `RunIndex`: one `RowSummary` per planned key and the
tallies (`tally.py::tallies`: the run tally and the same `rollup(rows)` grouped three ways)
(ADR 0015#rollup-one-rate-rule). `RunStore.reindex` builds it
from `rows.jsonl` (ADR 0004#rows-jsonl-gets-one).

<a id="reconstructing-0-12-7"></a>**The 0.12.7 `task.json`** is a view:
`pipeline/legacy/compat.py::task_json_view` projects one replicate's records and its plan entry onto
every 0.12.7 field, and `reports/publish.py::publish_pages` writes it as the Evalboard bridge record
of each executed replicate. The same `publish_pages` pass reads each replicate once and picks the
versions of the bridge keys: `environment_info` and `framework_version` come from the first row in
plan order whose execution recorded any version, else from the first executed row.
`pipeline/legacy/rollups.py::legacy_rollups` projects the index, the plan and the last grades onto
the 0.12.7 `experiment.json`, `variant.json` and `suite.json`, which `publish` writes after
`run.json` (ADR 0030#bridge-writes-0-12-rollups).

<a id="resolution-plan"></a>

## Resolution: the plan

`resolve/` is one pure function, `compile_plan(task_files, *, experiment, default_experiment,
options, settings, run_id, created_at, harness_settings) -> Plan | PlanErrors`; the `-D` overrides
travel in `PlanOptions`. It loads each file, fans out the dataset, merges the five layers with
`by_type`, applies `-D` and the prompt mutations, validates the resolved task, applies the
lenient drop, runs the checks and stages the plugins. Every command that compiles refuses what
`plan` refuses, except `run` and `execute`, which record a refused task file as an error row
(ADR 0014#run-records-refused-file); the phases trust the plan.

`TaskPlan` is frozen: the key, the resolved `TaskDefinition`, the authored values, the lineage,
the routes (agent, judge, simulator), the staged plugins with a digest per skill, the harness
(kind, pinned version, and the contract `Harness.contract_for` resolved for the config,
ADR 0003#contract-resolved-at-plan) and the image. `Plan` is written once, to `plan.json`, and its
digest is the resume key (ADR 0014#digest-depends-only-on-run).

The experiment defaults and each variant are one overlay field set
(ADR 0015), and a variant prompt replaces the task's
(ADR 0015#variant-prompt-replaces-defaults). Combination checks are `model_validator`s on each
kind's config model, run on the merged config.

`Harness.contract_for(config, settings, harness_settings)` runs first, and every plan check reads
the contract it gives. A harness `preflight(config, settings, harness_settings)` runs at plan time with no
environment, so it checks only what the host can know (ADR 0014#harness-version-probed-execute).
A `max_usd` that nothing prices fails the plan
(ADR 0008#max-usd-no-price). The CLI version inside an environment is probed at execute start
(ADR 0014#harness-version-probed-execute).

<a id="plan-checks"></a>**The plan checks.** One pass reports every refusal of every file
(ADR 0014#one-pass-reports-every). `resolve/checks.py::validate_resolved_task` runs every check
of a task in one order (ADR 0014#one-pass-reports-every), and
`resolve/contract.py::validate_harness_contract` checks the contract.
`resolve/render.py::render_plan` prints one line per `PlanError`, with the layer that set the
value. For each row, `plan` prints the resolved config with lineage, the contract check, the
harness version (or `probed at execute`), the route, the price, the turn cap and the token
budget of a simulated task, the staged skills and the image;
`tests/unit/resolve/snapshots/plan_corpus.txt` holds that output. ADR 0014 holds what `plan`
refuses and warns about.

`run` and `execute` stop on a failure of the whole plan, and record a failure of one file as an
error row (ADR 0014#run-records-refused-file). The row is replicate 0, and its text is every distinct
refusal line of the file, as `plan` prints it. `--strict` refuses more files in the same way.

| Source | Where | What `run` does |
|---|---|---|
| The experiment does not load | `pipeline/compile.py::compile_tasks` | stops |
| A `-D` or CLI option does not parse | `cli/run_command.py::run_pipeline` | stops |
| Two entries plan one key | `resolve/plan.py::_duplicate_error` | stops |
| No entry resolved | `resolve/plan.py::compile_plan` | stops, with every refusal |
| The plan holds a credential (a refusal text too) | `pipeline/redact.py::refuse_inline_credentials` | stops at admit |
| The file does not read, is not YAML, fails its schema, fails a load check, or its dataset does not expand | `resolve/plan.py::_load` | an error row |
| A legacy key under `--strict` | `resolve/plan.py::_load` | an error row |
| A variant merge or a resolved-task check fails (the harness contract, a route, the driver's host, a harness not installed, `preflight`, the grading material, a pattern) | `resolve/plan.py::compile_plan` → `validate_resolved_task` | an error row, also when the host causes it |

`admit`'s own refusals (a resolved task id that is not a portable name, a dialog that cannot be
graded, a keyless direct route, a dead proxy, `--workspace-dir` with more than one entry) are not
plan refusals; they still stop the run.

<a id="environment-layer"></a>

## The environment layer

An environment runs processes and moves bytes; it decides nothing (arch#rule-policy-host-processes). The layer owns the
two drivers, the workspace builder and the `Workspace` implementation. ADR 0010 holds the
drivers, ADR 0011 the material, HOME and workspace, ADR 0012 the grade environment,
ADR 0028 the images and the framework mounts, and ADR 0027 the Windows host.

<a id="environment-protocol"></a>**The `Environment` protocol** (`env/protocol.py`). An
environment starts and stops; runs a command (`exec`) or a process (`exec_stream`); interrupts
or kills a process group (`interrupt`, `kill`; ADR 0010#interrupt-and-kill-only); hands the agent
its files (`hand_over`); kills every process left after the agent's group (`sweep`), sparing one
process by identity (ADR 0010#one-spared-process-named); gives the workspace back to the host
user (`give_back`, ADR 0010#preserve-gives-workspace-back); moves and reads files; lists the
paths changed outside the workspace (`diff`); and gives a new environment for a fresh grade
(`restored`). `capabilities` states isolation and user;
`adapter_runtime` names the interpreter and the adapter files as the environment sees them.

<a id="environment"></a>**Its rules.** A timeout is a `CommandResult` with `exit_code=None`,
never an exception. So is a command that could not start, except a grade command:
`EnvWorkspace.run` asks `exec` to raise it (ADR 0012#enverror-grade-leaves-row). Only the
environment knows its PATH, so a caller passes `path_prepend`. Each
environment stages material in one scratch directory outside the workspace and removes the temp
trees that it makes (ADR 0020#owner-mkdtemp-removes). Four network build commands retry, and no
other (ADR 0010#four-network-build-commands).

<a id="docker"></a>**The docker driver** (`env/docker.py`). One container serves a replicate:
`docker run --init` with a bounded keepalive (ADR 0010#keepalive-is-bounded), `docker exec` for
each command, the workspace as a host bind mount. The agent runs as `sandbox.docker.user`:
uid 1000 by default, any uid above 0, or `root` (ADR 0010#docker-agent-runs-uid). A pinned static busybox, mounted read-only at
`/opt/coder-eval/grader`, runs the reads, the sweep and the copy-in
(ADR 0012#grade-runs-own-tools). A signal names a process, never the container
(ADR 0010#signal-names-process-never). Owner labels let a run sweep a dead owner's containers
(ADR 0010#run-sweeps-dead-owner). The skills are one read-only tree per run
(ADR 0028#one-read-only-skill-tree), the adapter files are two read-only mounts
(ADR 0028#adapter-files-read-only), and a harness's vendor dir is one read-only mount under
`/opt/coder-eval/vendor` (ADR 0028#vendor-dir-read-only).

<a id="framework-image"></a>**The images.** `docker/Dockerfile` builds `coder-eval-agent`: the
vendor CLIs, a task Python, and the adapter kit, a root-owned Python with the three vendor SDKs
off `PATH` (ADR 0021#kit-carries-three-sdks). It holds no coder-eval code.
`docker/Dockerfile.runtime` is the kit for a task that brings its own base image. The pins are
in arch#values-environments.

<a id="tempdir"></a>**The tempdir driver** (`env/local.py`) runs the agent on the host, as the
user, in a fresh workspace (ADR 0010#tempdir-replicate-gets-fresh). The skills and the harness
state are the user's. The record states
`isolation: none`.

<a id="two-environments-per-task"></a>**The grade boundary.** The grading material stays out of the agent's environment
(arch#rule-grading-material-never) by a boundary in time. By
default the grade runs in the execute environment (ADR 0012#grade-isolation-fresh-grades): the
turns, the reap and `sweep()`, then the material is copied in and the checkers run; a grade
command runs as the agent (ADR 0012#grade-commands-run-as-agent). The material is removed, and
then `post_run` and a second sweep run (ADR 0012#post-run-runs-after). `grade_isolation: fresh` grades in a new container from
`restored()` (ADR 0012#grade-isolation-fresh-grades). A root agent can still change the
toolchain, so the grader layer runs the framework's reads and a grade command's shell
(ADR 0012#grade-runs-own-tools), and
`Grade.integrity` records each path changed outside the workspace on an in-run grade when the task sets
`sandbox.docker.integrity` (ADR 0012#grade-integrity-records-what). One `grade()` gets its environment three ways
(ADR 0012#one-grade-three-ways). Under tempdir the record says that there is no boundary.

<a id="grade-detectors"></a>**The detectors.** `tests/contract/env/test_boundary.py` holds four
detectors under docker, and two adversarial live tasks test the boundary.

<a id="workspace-builder-workspace-protocol"></a>**The workspace builder and the `Workspace`.**
`env/workspace.py::build_workspace` applies a list of steps: the template, the Python and Node
environments, mock paths, the recorder shim (ADR 0011#recorder-shim-carries-own), HOME
(ADR 0011#login-files-ones-harness), the plugins, the registered vendor steps, then `pre_run`.
Checkers get a `Workspace` (`kernel/ports.py`), not an environment, except a check that grades a host
copy (ADR 0032#host-copy-uses-environment); its implementation over
an `Environment` lives here, with path containment inside it. The final grade of a `record_cli`
task writes the recorder log into the workspace (ADR 0011#final-grade-writes-recorder-log). Under
`grade_isolation: fresh` that is the grade container's workspace: a bind-mounted workspace is the
shared one, and a `working_dir` image's copy goes away with that container. In a dialog the log
also holds a between-turns criterion's calls to a recorded tool, because they reach the live log
before the next attempt reads it. The final grade's own calls stay out of it, because they come
after the last attempt read the live log; the 0.12.x log holds them too.

<a id="harness-layer"></a>

## The harness layer

<a id="harness-what-plugin-implements"></a>**What a plugin implements.** A harness class derives
from exactly one of `CliHarness` and `AdapterHarness` (`harness/base.py`,
ADR 0003#harness-builds-exactly-one). It declares a `kind`, a `HarnessContract`
(`schema/inputs/harness_contract.py`), a config model with `extra="forbid"`, a `version_range`
and its own settings (ADR 0003#session-reads-plugin-settings). It implements `preflight`,
`effective_model` when its launch fills in or rewrites a model (ADR 0003#harness-names-effective-model),
`probe`, `launch(spec: LaunchSpec) -> CliLaunch | AdapterLaunch | None` (`harness/launch.py`)
and a pure `decode(item) -> Iterable[Fact]`. `Fact` is a closed union in `kernel/facts.py` with
no clock, cost or I/O handle (ADR 0005#decoder-turns-line-facts). A decoder names an error's kind
from structure; the host decides the retry (ADR 0006#decoder-names-kind-host).

<a id="six-built-ins-two"></a>**Two transport shapes.** A `CliHarness` is a process whose
stdout lines, and the lines of the files it names in `CliLaunch.follow`, are decoded (ADR 0026):
OpenCode, Pi, Grok Build, Freehand and Delegate; `none` launches nothing.
An `AdapterHarness` runs its vendor SDK in the replicate's adapter process inside the environment
(ADR 0021#one-adapter-per-replicate): Claude Code, Codex and Antigravity. No vendor SDK runs in
the host process, so the SDK's full option set agrees with
arch#rule-policy-host-processes, and the adapter relays each
in-process tool call to the host (ADR 0021#host-keeps-every-decision). Each harness has the one
shape that its vendor gives (ADR 0018#each-harness-has-one).

<a id="claude-code"></a>**Claude Code** (`harnesses/coder_eval_claude`). The adapter runs the Claude
Agent SDK, and its own transport spawns the environment's `claude` and tees both directions of the
CLI's stream-json (ADR 0017#sdk-runs-replicate-s). So the stream is `cli_line`, and the decoder
needs no SDK (ADR 0004#cli-line-stream-stores). On the LiteLLM route the CLI speaks Anthropic
Messages and sends the cost header (ADR 0008#proxy-join-core). The argv is the SDK's own (ADR
0017#argv-sdk-s-own). The values are in arch#values-claude-code.

<a id="opencode-and-pi"></a>**OpenCode and Pi** are `CliHarness` decoders over
`opencode run --format json` and `pi -p --mode json`, and they own their provider configuration
(ADR 0018). A decoder reads `stdout` and its followed files only and keeps no launch value.
The values are in arch#values-other-harnesses.

<a id="grok-build"></a>**Grok Build** (`harnesses/coder_eval_grok`) is a `CliHarness` decoder over
`grok --output-format streaming-json`. It reads the applied model back from the one key of
`end.modelUsage`, and the kind of an error from the `http_status` of the `Internal error:` JSON body
(ADR 0024#grok-error-from-status). It honours the route: the direct route calls the endpoint that
`GROK_BASE_URL` names, the Bedrock route calls the regional `bedrock-runtime` OpenAI endpoint (ADR
0024#grok-reads-route-like-claude), and the LiteLLM route calls `<LITELLM_BASE_URL>/v1` with the
cost header (ADR 0008#proxy-join-core). The values are in arch#values-other-harnesses.

<a id="freehand"></a>**Freehand** (`harnesses/coder_eval_freehand`) is a `CliHarness` decoder over
`freehand -p - --json`, with the prompt on stdin (ADR 0025#freehand-print-json-transport). It
reads the applied model back from `result.model` (ADR 0025#freehand-model-from-result), and the
kind of an error from `result.status`, never from the exit code
(ADR 0025#freehand-status-gives-error-kind). Its usage comes from its session journal, one delta
for each model call; `result.usage` is the turn's `UsageTotal`
(ADR 0025#freehand-usage-from-journal, ADR 0026). It honours the route: the direct and the LiteLLM route
with the Anthropic or the OpenAI provider, Bedrock with the Anthropic provider
(ADR 0025#freehand-key-by-provider); on the direct route the OpenAI provider calls the endpoint of
ADR 0025#freehand-openai-endpoint-setting; a LiteLLM run carries no cost tag
(ADR 0025#freehand-cost-tag-cannot-travel). The OpenAI provider sends its requests through
`urllib`, which verifies TLS with the CA paths of the Python that runs Freehand, not with `certifi`.
The values are in arch#values-other-harnesses.

<a id="codex"></a>**Codex** (`harnesses/coder_eval_codex`). The adapter runs one `openai-codex`
client per turn over the environment's `codex app-server`, and the stream stores the SDK's
notifications. A stop is the vendor's cooperative interrupt
(ADR 0018#codex-s-interrupt-cooperative). `after` mines the sub-agents' rollout files.

<a id="antigravity"></a>**Antigravity** (`harnesses/coder_eval_antigravity`). The adapter runs
the `google-antigravity` agent, which spawns `localharness` in the same environment, so no host
network is needed (ADR 0021). Usage is the conversation's
cumulative total, booked as rises. The host closes a turn that waits on a backgrounded job
(ADR 0018#antigravity-runs-local-harness). A run with a tool restriction denies both subagent
calls by policy, because the SDK's policies do not reach a subagent's own calls
(ADR 0018#antigravity-restriction-denies-subagent). The model can still define and list subagents:
the policy does not check those steps, and `define_subagent` writes an `agent.md` under the SDK's
app data dir, not in the workspace. The spawn stays denied.

<a id="delegate"></a>**Delegate** (`vendors/uipath/coder_eval_uipath/delegate`) is a
`CliHarness` behind the `[uipath]` extra: one `node host.mjs` process per turn
(ADR 0023#delegate-one-shot-node). The host offers only the staged skills
(ADR 0023#only-offered-skills-reach) and, at every exit, kills what its turn started. It gets its
credential as the first stdin line, which the runner never stores
(ADR 0009#cli-credentials-first-stdin-line); under docker the SDK is the host's install, mounted
read-only as the harness's vendor dir (ADR 0023#delegate-runs-under-docker).

<a id="turnrunner-kernel-owns-turn"></a>**The kernel owns the turn.** `TurnRunner.run_turn` is
one implementation for every harness, on two arms with one kill path
(ADR 0007). On the `cli` arm it spawns the CLI; on the adapter arm it
drives the replicate's adapter, which it starts once and keeps between turns
(ADR 0021#one-adapter-per-replicate). It stores every line before it decodes it, then feeds
the facts to the reducer and the monitor. The deadline is runner state
(ADR 0007#deadline-runner-state-not). The reap is SIGINT, then SIGKILL to the group, then
`env.sweep()` (ADR 0007#reap-sigint-then-sigkill); an adapter's stop is a `stop` line
(ADR 0021#stop-line-failure-retires). `run_turn` never raises.

<a id="turn-runner"></a>**Finalize and retry.** `TurnAttempt._verdict` gives an attempt's
outcome, and the first match wins: an unenforceable monitor, the deadline, a latched stop that
stopped the turn (ADR 0007#budget-stop-ends-attempt), the stall, a decoded harness error, a
runner failure, then a clean end (ADR 0007#clean-exit-before-turn). A budget that the closing
facts of `finish` cross latches after `finish`, with no kill, and `attempt_ended.finish_outcome`
records the outcome that `finish` was told.
`kernel/retry.py::decide_retry` retries only a crashed attempt with zero tool calls
(ADR 0006#retry-needs-attempt-zero; arch#values-retry), within the kind's retries and the task's
`run_limits.max_turn_retries` cap (ADR 0006#retry-table-keyed-kind). Every attempt is a trajectory turn entry
and an `attempt_ended` line.

<a id="turnreducer-one-reducer-one"></a>**`TurnReducer`** (`kernel/reducer.py`) is the one
reducer (ADR 0005#decoder-turns-line-facts). It owns the open tools, the token deltas, the
timing windows (ADR 0005#one-module-computes-durations), both identities, the price
(ADR 0008#one-price-rule-serves) and the ATIF steps. `snapshot()` gives the trajectory at any
time.

<a id="turnmonitor"></a>**`TurnMonitor`** (`kernel/monitor.py`) owns the caps and budgets
(ADR 0005#monitor-built-reducer). It latches them as facts arrive and evaluates armed live
criteria through the `LiveVerdict` port (ADR 0005#armed-criteria-evaluated-resolved), so the
kernel imports no criterion (ADR 0002#layers-point-down).

<a id="dialog"></a>**Dialog mode.** `DialogDriver(runner, simulator, grader, config)` runs the
opener, then a turn and a simulator reply until a stop rule of `config` fires. `grader` is required, so `execute` of a
simulated task cannot be built. Per-turn criteria run through `grade()` and stage no grading
material (ADR 0012#between-turns-check-stages). The default `UserSimulator` is one model call
through the `Completion` port and reads only the task description
(ADR 0015#simulator-reads-description-own). A `ScriptedUser` sends `simulation.turns` and calls no
model (ADR 0015#scripted-dialog-sends-turns). A dialog needs a kind whose contract has
`session_resume`. Each turn's `LaunchSpec.dialog` is true (ADR 0003#harness-learns-dialog-from-spec).

<a id="grading"></a>

## Grading

Grading owns the checkers, the judges, the suite verdict and the `LiveVerdict` implementations.
It reads a `Workspace` from `kernel/ports.py`: path containment is in the workspace, and `run` takes
an explicit environment, never `os.environ`. Only an agent judge and a plugin's check that grades a
host copy use the `Environment` (ADR 0032#host-copy-uses-environment).

<a id="checkers"></a>**The checkers.** `grading/registry.py` holds one entry per criterion type:
the model, the checker, the live verdict, its contract cases, `read_only` and
`export_refusal` (ADR 0032). A plugin adds an entry, its model included, through `coder_eval.criteria`,
and an unknown type is refused at load (ADR 0032#criterion-union-is-open). A checker is
`async def check(criterion, ev: Evidence) -> CriterionResult`; the frozen `Evidence` holds the
workspace, the trajectory, the recorder lines and the task and reference directories. Criteria
run one at a time, in declaration order. A result that is not an ordinary score is one of four
kinds (ADR 0013#result-not-ordinary-score): missing evidence and an `llm_judge` with no score in
range after its last attempt are unrunnable, a failure that the checker owns is a measured 0.0
(`scored_zero`), and an infrastructure fault escalates and leaves the row ungraded
(ADR 0013#criterion-does-not-turn). After an execution fact, only the diagnostic subset runs,
into `Grade.diagnostics` (ADR 0015#after-execution-fact-nothing). The
gate is `all` over the gating criteria, or `armed` after an early stop
(ADR 0013#all-gate-fails-no, ADR 0013#armed-gate-counts-decided). The `reference_comparison`
scorers are in `grading/scoring.py` (arch#values-reference-and-judge).

<a id="judges"></a>**The judges.** `llm_judge` and `agent_judge` share one verdict path in
`grading/judge.py` and one verdict tool (ADR 0031#verdict-arrives-through-one). The LLM judge
calls a transport of `kernel/llm/` (the Messages API for direct and Bedrock routes, or LiteLLM),
which `kernel/llm/route.py::transport_for` picks. The agent judge runs a harness through
`TurnRunner.single` on a scratch copy of the workspace: under docker in a container of its own on
the executed image, never on a commit of the agent's container, and under tempdir on the host
(ADR 0031#agent-judge-runs-in-container). It runs under its security floor (ADR 0031#judge-floor-wins), with the verdict tool in-process and its
calls relayed by its adapter; `plan` refuses a kind that cannot host it. Agent text reaches a
judge only inside a fence (`kernel/fence.py`, ADR 0031#agent-text-reaches-judge). No judge runs
after a terminal agent failure. A transcript goes to `judge/<grade>-<n>.yaml`.

A judge container gets the harness contract's `home_files`, its `login_files` only when the login is
the judge's credential, and neither under `CODER_EVAL_NO_CLAUDE_MOUNT`. It has these limits, beside
those of `SECURITY.md`:

- A detached grade has a credential-free mapping, so its judge needs a copied login file or a route
  credential from `Settings`. A macOS keychain login cannot be copied, so with it the judge fails
  with `AGENT_AUTH_ERROR`.
- A task image without the judge's CLI fails the judge's start, as a host without the CLI does.
- The recorded judge versions (`pipeline/host_versions.py::judge_packages`) are the host plugin's.
  The CLI version is the image's, which the execute record pins by its digest.

`grading/suite.py::grade_suite` and `schema/records/tally.py::rollup` are pure, and no renderer
computes a verdict. A score is `Measured | Unmeasured`, so `score or 0` cannot be written.

<a id="pipeline-store"></a>

## Pipeline and store

<a id="pipeline"></a>**The phases.** `pipeline/run.py::run(admit(plan, options, store, session),
session) -> RunResult` runs one task per plan entry in an `asyncio.TaskGroup` under
`max_parallel`, started in the order of `pipeline/run.py::start_order`
(ADR 0015#run-start-order-seeded). `admit` makes every refusal and decision before anything runs.
`execute` runs one replicate: the environment, the harness probe, the workspace with `pre_run`,
the turns, the reap and sweep, the `outcome` line, the cost join and the records. The caller runs
`post_run` after the grade (ADR 0012#post-run-runs-after). A build failure
is `BUILD_FAILED`. `grade` grades in its caller's environment and appends one `grades.jsonl`
line. Each replicate's cleanup runs to its end (ADR 0007#cleanup-runs-end-under): it preserves
the workspace, then stops the environment (ADR 0011#finalize-preserves-then-stops). The first
Ctrl-C cancels (ADR 0007#first-ctrl-c-cancels). A LiteLLM agent route draws a nonce, tags each
call with it and joins the proxy log after the turns (ADR 0008#proxy-join-core). `RunResult` is
frozen and never written; its `exit_code()` is the exit code of every run-shaped command.

**The store.** `pipeline/run_store.py::RunStore` is the only writer of the run directory
(arch#rule-one-writer-per, R02): the atomic writes, the appends to `grades.jsonl` and `rows.jsonl`, `reindex()`,
and `status(key) -> Pending | Executed | Graded(n)`. It redacts each text that it writes
(ADR 0009#one-chokepoint-runstore-redacts). `write_plan` refuses a different plan.

<a id="resume"></a>**Resume and detached grading.** `pipeline/resume.py::decide(status, phases)`
is resume, and a torn file reads `Pending`. With `--retry-errors`, `admit` first retires each
finished row in an error bucket to `<NN>.retried-<n>` (`RunStore.retire`), so that row reads
`Pending` and executes again. `pipeline/evaluate.py::grade_stored` grades a stored
execution over a copy of `artifacts/` (ADR 0011#detached-grade-reads-copy), in a container of the recorded image (another known digest is
refused) or, with
`--allow-host-grading`, on the host (ADR 0012#one-grade-three-ways). A stored run directory is
untrusted: `pipeline/recorded_gate.py` lists what its plan would make this host do, and
`evaluate` refuses that list without `--allow-recorded-commands`
(ADR 0012#stored-run-directory-untrusted). `pipeline/evaluation.py` admits and grades
`evaluate TASK DIR`.

<a id="telemetry"></a>**Usage telemetry.** `cli/telemetry.py` is the only module that imports
OpenTelemetry. It emits the 0.12.7 events: `CoderEval.Run.Start` for `run` and `execute`,
`CoderEval.Task.End` for each replicate that a command executes or grades, and
`CoderEval.Cli.<name>` for each command, with a task or variant id only as a one-way hash; it is
on by default, and `TELEMETRY_ENABLED=false` turns it off (ADR 0016#telemetry-keeps-0-12-7-strings).

<a id="run-md-junit-publish"></a>**`run.md`, JUnit and `publish`.** After the index,
`reports/publish.py::publish` writes the pages, the variant pages
(ADR 0016), the `task.json` bridge records and `junit.xml` on request,
then `run.json` with the bridge keys (ADR 0030#bridge-writes-0-12) and the 0.12.7 roll-up files
(ADR 0030#bridge-writes-0-12-rollups). `report` writes no `run.json` and no roll-up. A template
lays out a typed view and gets no number (ADR 0016#template-gets-typed-view), so a renderer
decides no verdict. A publish failure never changes the exit code.

<a id="html-reports"></a>**The HTML reports** are Jinja2 templates over the same views, escaped
everywhere, with no external resource (ADR 0016#jinja2-renders-pages). `run.html` renders the
`RunView` of `run.md`, each executed replicate gets a `task.html`, and every link to a task page
goes through `reports/templating.py::task_link`.

<a id="cli-compatibility-map"></a>

## CLI compatibility map

The CLI takes every 0.12.7 option with its 0.12.7 meaning, or refuses it with its replacement
(exit 2). The refused options are `report --rebuild` (`aggregate`), and `--logging-dir`
(`--run-dir` or `--log-file`) and `--artifacts-dir` (`--workspace-dir`) of `run` and `execute`.
`tests/unit/cli/snapshots/cli_surface_0127.json` holds the 0.12.7 surface. The internal
`_run-task-internal` command is gone.

- The selection and value options of `run` and `execute` (`-e`, `-t`, `--exclude-tags`,
  `--include-skipped`, `-T`, `-m`, `-b`, `--repeats`, `--sample`, `--sample-per-stratum`, `-D`,
  `--driver`) are `compile_plan` inputs. `execute` is the `{execute}` phase set.
- `--run-dir` and `--resume` are the `RunStore` root and `status(key)`.
- `--preservation-mode` says how the workspace ends; `--workspace-dir` roots a
  `LocalEnvironment` at a path, for `CoderEvalAgent`.
- `-j`, `-v`, `--log-file`, `-s` and `--junit-xml` set the concurrency, the logs, the progress
  display and a renderer.
- `plan` prints the plan and every refusal. It takes the override options of `run` (`-T`, `-m`,
  `-D`, `--driver`, `-b`, `--repeats`).
- `evaluate TASK DIR`, `evaluate TASK RUN_DIR` and `evaluate RUN_DIR` grade a path, a stored
  execution with new criteria, and a stored execution with its own plan; the gates are in
  arch#resume.
- `--format harbor` writes a replicate's trajectory to the run root, or, on `evaluate`, reads
  an ATIF file as the trajectory.
- `report`, `aggregate` (`--rederive` decodes the streams again), `export --format harbor` and
  `harbor reward` read the store or the plan.

The environment variables have their 0.12.7 names or the vendor CLI's own: the core ones in one
`Settings` model, the Codex and Gemini ones and Claude Code's `IS_SANDBOX` and
`CLAUDE_CODE_BUBBLEWRAP` in each plugin's settings (ADR 0003), the UiPath ones in `vendors/uipath/`.

<a id="cli"></a>**The CLI** (`cli/`) holds the Typer signatures and what the commands print.
`pipeline/options.py::RunOptions` is the one frozen declaration of what the phases read beyond
the plan. One `pipeline/session.py::Session` per command holds the settings and the redactor,
and the plan compiles from a credential-free environ (ADR 0009#resolution-never-sees-credential).
A refused option exits 2 (ADR 0016#refused-option-exits-2).
`tests/unit/cli/snapshots/cli_surface.json` holds the option names.

<a id="run-log"></a>**What a run logs.** Every line is redacted, then coloured
(ADR 0009#every-log-line-terminal), and verbosity is a count (ADR 0016). A
line inside a replicate carries its `[<variant>/<task>/<NN>]` tag, a TTY shows a progress bar,
and one epilogue (`cli/summary.py::finish`) names why a run did not pass
(ADR 0016#one-epilogue-names-why).

<a id="extension-spi"></a>

## The extension SPI

A plugin registers through three entry-point groups, one registry each:
`coder_eval.harnesses` (harness classes, the built-ins included), `coder_eval.criteria` and
`coder_eval.workspace` (builder steps) (ADR 0003#three-entry-point-groups). A broken plugin is
a named error, never skipped in silence, and `SPI_VERSION` is checked at registration. A broken
criterion package refuses only what uses its type (ADR 0032#broken-package-refuses-its-type).
A plugin imports only `coder_eval.spi`, and
import-linter holds it (ADR 0003#entry-points-one-list). [EXTENDING.md](../EXTENDING.md) is
the guide.

<a id="spi-surface"></a>**The SPI surface.** `coder_eval.spi` exports exactly what the plugins
and the third-party example (`tests/third_party/`) import: the protocols, the config base, the
contract types, the fact union, `price_turn`, the error kinds, the record models, and the shared
stored-line readers and decoder helpers (ADR 0003#stored-line-readers-written; arch#values-spi).

<a id="testing-kit"></a>**The testing kit.** `coder_eval.testing` gives `replay` and the
identity checks (ADR 0029#kit-exports-pinned-lists). `conformance` runs a harness against a fake
child that audits what it received, through shared scenarios over a `ConformanceKit`.
`goldens` compares decode cases and stream goldens, which are stored files
(ADR 0029#decoder-output-data-one). `bench` runs one probe task per enforced row through the
real pipeline (ADR 0029#bench-has-four-verdicts). `scrub` turns a live stream into a committed
fixture and refuses one that still names the host (arch#recording-scrub).

<a id="uipath"></a>**`vendors/uipath`** is the `coder-eval-uipath` package behind the `[uipath]`
extra. It registers the `uipath_eval` criterion, the plugin-tools workspace step (which sets
`PLUGIN_TOOLS_DIR` and records the `uip` versions) and the Delegate harness
(ADR 0023). Without the extra, a task that uses `uipath_eval` is refused at load, and the message
lists the extras.

<a id="harbor"></a>**Harbor.** `reports/harbor/` packages a plan as Harbor tasks: the packager
is pure, and `write.py::write_tree` is its one writer. The export refuses what Harbor cannot run
and warns about what it drops. `harbor reward` writes the last grade's measured score.
`CoderEvalAgent` lives in `vendors/harbor/` behind the `[harbor]` extra; there is no Harbor
environment.

<a id="guardrails"></a>

## Guardrails

A type holds a rule where it can; a tool holds what a type cannot: import-linter, ruff, pyright
and the size budget (ADR 0020#tool-holds-rule-can). The custom `R` rules hold the rest.
`tests/lint/README.md` is the one list of the rules
(ADR 0020#tests-lint-readme-md).

<a id="dev-loop"></a>**The dev loop.** `make verify` is the gate (ADR 0020#make-verify-gate-every)
and `make quick` the inner loop (ADR 0020); mutation testing is opt-in
(`make test-mutate`). CI runs `quality-gate` (ADR 0020#ci-gate-runs-parallel),
`no-uipath-extra`, `litellm-proxy-pins`, `smoke`, `action-dogfood`, `windows` and `windows-smoke` on a pull request
(ADR 0020#action-dogfood-agentless,
ADR 0027#windows-job-runs-passing, ADR 0027#windows-smoke-runs-hello); the live suites run
in `live.yml`, one job per group, on a same-repo pull request and on a push to `main` or `develop`
(ADR 0020#live-jobs-run-per-group, ADR 0020#live-require-fails-unmet), and `live-gate` joins them
(ADR 0020#live-gate-joins-groups), on the models of
`tests/live/models.py::LIVE_MODELS` (ADR 0020#live-tests-use-haiku).

<a id="docs-site"></a>**The docs site** is the `mkdocs.yml` nav over `docs/`. `make generate`
writes the JSON Schemas, the reference pages, the parity page and the doc indexes, and R09 fails
a drifted copy.

<a id="recording-scrub"></a>**The live-recording scrub.** `coder_eval.testing.scrub.scrub_stream` turns a
live stream into a fixture (ADR 0009#live-recording-scrubbed-beside): stable stand-ins for ids,
masks for host paths and identity, and no handshake, hook or rate-limit lines.

## Appendix D. Decided values

One row per decided value that no ADR decision states in full. The site holds the value; the test
fails when it changes, and "none" means no test fixes it.

<a id="values-repository"></a>

| Value | Site | Test |
|---|---|---|
| One version in all fourteen versioned files and every sibling `==` pin | `tools/set_version.py::versioned_files` | `tests/test_action_version_pin.py::test_every_versioned_file_agrees` |
| A version is a final `X.Y.Z` with no leading zero | `tools/set_version.py::VERSION_PATTERN` | `tests/unit/tools/test_set_version.py::test_write_refuses_a_version_that_is_not_final` |
| `dev`, `all` and `harbor`: every extra that the gate collects (`all` holds `uipath` and every harness extra) | `Makefile::SYNC_EXTRAS` | none: `make verify` fails to collect |
| The telemetry default is a built-in ingestion-only Application Insights key; `TELEMETRY_CONNECTION_STRING`, `APPLICATIONINSIGHTS_CONNECTION_STRING` or `UIPATH_AI_CONNECTION_STRING` replaces it | `src/coder_eval/schema/settings.py::_DEFAULT_TELEMETRY_CONNECTION_STRING` | `tests/unit/schema/test_settings.py::test_every_telemetry_alias_overrides_the_default` |

<a id="values-records"></a>

| Value | Site | Test |
|---|---|---|
| A stamp is naive UTC in memory and ISO 8601 with `Z` on disk, because JavaScript reads an offset-less stamp as local time | `src/coder_eval/schema/records/common.py::Stamp`, `src/coder_eval/kernel/timing.py::utc_now` | `tests/contract/schema/test_record_write_rules.py` |
| `Millis` keeps 3 decimals and `Seconds` 6, on write only, so float noise is not stored | `src/coder_eval/schema/records/common.py::MS_DECIMALS` | `tests/contract/schema/test_record_write_rules.py` |
| `trajectory.json`, `execution.json` and the trajectory extension omit null keys; a missing key is `None` | `src/coder_eval/pipeline/run_store.py::write_trajectory` | `tests/contract/schema/test_record_write_rules.py` |
| Every nullable record field defaults to `None`; `plan.json`, `grades.jsonl`, `stream.jsonl`, `rows.jsonl` and `run.json` write their nulls | `src/coder_eval/schema/records/` | `tests/contract/schema/test_record_write_rules.py::test_every_nullable_field_defaults_to_none` |
| `migrate` writes a 0.12.7 stamp unchanged with `Z`, because the recording host's zone is unknown | `src/coder_eval/pipeline/legacy/run.py::migrate_run` | `tests/contract/schema/test_evalboard_bridge_parity.py::test_the_times_match_the_old_run_json` |
| On Windows the run store tries the open for an append, the open of a replicate log and the `os.replace` of an atomic write at most 50 times, 10 ms apart, while a sharing violation refuses it | `src/coder_eval/kernel/timing.py::SHARING_TRIES`, `SHARING_PAUSE_SECONDS` | none |
| `schema_version` is `"1"` for every record and the extension | `src/coder_eval/schema/records/common.py::SCHEMA_VERSION` | `tests/contract/schema/test_record_round_trips.py` |
| The run id is the `--run-dir` name when it has the `%Y-%m-%d_%H-%M-%S` shape, else that format of the compile instant | `src/coder_eval/pipeline/run_layout.py::RUN_ID_FORMAT` | `tests/unit/pipeline/test_compile.py::TestTheRunId`, `tests/unit/pipeline/test_run_store_layout.py` |

<a id="values-limits"></a>

| Value | Site | Test |
|---|---|---|
| The `uipath_eval` timeout is 300 s and always reaches the command | `vendors/uipath/coder_eval_uipath/criterion.py::UiPathEvalCriterion` | `vendors/uipath/tests/test_criterion.py` |
| `sandbox.limits.timeout` defaults to `None` and bounds nothing | `src/coder_eval/schema/inputs/sandbox.py::ResourceLimits` | `tests/unit/resolve/test_checks.py::TestLimitsWarnings` |
| `max_memory_mb`, `max_cpus`, `max_pids` and `max_disk_mb` warn once under a non-docker driver, because only docker applies them | `src/coder_eval/resolve/checks.py::_DOCKER_ONLY_LIMITS` | `tests/unit/resolve/test_checks.py::TestLimitsWarnings` |

<a id="values-lifecycle"></a>

| Value | Site | Test |
|---|---|---|
| `interrupt_seconds` 5.0 and `reap_seconds` 5.0, two budgets; `turn_timeout_s` `None` is no deadline | `src/coder_eval/harness/attempt.py::RunnerBudgets` | none |
| 0.05 s between reads of `returncode`: the bound on the group kill after a leader's exit | `src/coder_eval/env/protocol.py::EXIT_POLL_SECONDS` | none |
| 2.0 s for each pipe drain after the leader's exit | `src/coder_eval/harness/kill.py::DRAIN_SECONDS` | `tests/unit/harness/test_runner_fake_cli.py` |
| 0.5 s between two reads of a followed file | `src/coder_eval/harness/follow.py::POLL_SECONDS` | `tests/unit/harness/test_follow.py` |
| 2.0 s after the kill before `until_abandoned` abandons the drive | `src/coder_eval/harness/kill.py::KILL_GRACE_SECONDS` | `tests/unit/harness/test_runner_fake_cli.py` |

<a id="values-reference-and-judge"></a>

| Value | Site | Test |
|---|---|---|
| 5000: difflib runs `autojunk=False` up to it and autojunk past it, because the exact match grows faster than quadratic | `src/coder_eval/grading/scoring.py::EXACT_SIMILARITY_LIMIT` | `tests/unit/grading/test_scoring.py::TestAutojunk` |
| `reference_comparison.pass_threshold` defaults to 0.8, the one threshold | `src/coder_eval/schema/inputs/criteria/trajectory.py::ReferenceComparisonCriterion` | `tests/unit/grading/test_reference.py::test_the_default_threshold_is_0_8` |
| 20 characters: a reference line this long is a judge scrub key, beside the whole file | `src/coder_eval/grading/judge_context.py::MIN_LINE_KEY_CHARS` | `tests/unit/grading/test_judge_context.py::TestScrub` |
| 1,000 characters: a text shorter than this is scanned for each scrub key, and a longer one gets the key lookup | `src/coder_eval/grading/judge_context.py::MIN_LOOKUP_TEXT_CHARS` | `tests/unit/grading/test_judge_context.py::TestScrub` |
| 1,000 characters: a scrub key longer than this is searched for in the text, not looked up | `src/coder_eval/grading/judge_context.py::MAX_LOOKUP_KEY_CHARS` | `tests/unit/grading/test_judge_context.py::TestScrub` |
| 200 text files and 2 MiB of text: over either, no judge grades with the reference, unless an `agent_judge` raises its limit | `src/coder_eval/schema/inputs/criteria/judges.py::DEFAULT_REFERENCE_LIMITS` | `tests/unit/resolve/test_checks.py::TestReferenceFiles` |
| 1,000 characters: a command in the judge's tool-call list and in the judge transcript is whole up to this length, else its head and its tail | `src/coder_eval/grading/judge_context.py::COMMAND_CHARS` | `tests/unit/grading/test_judge_context.py::TestSummarizeCommands::test_a_command_up_to_the_cap_is_whole` |
| The simulator's thinking budget: 2048 tokens; with the default 1024 of `simulation.max_reply_tokens`, one call spends at most 3072 over thinking and text together | `src/coder_eval/harness/simulator.py::SIMULATOR_THINKING_TOKENS` | `tests/unit/harness/test_simulator.py::TestWhatTheCallCosts` |

<a id="values-spi"></a>

| Value | Site | Test |
|---|---|---|
| The canonical tools: `Agent`, `AskUserQuestion`, `Bash`, `Edit`, `Glob`, `Grep`, `NotebookEdit`, `Read`, `Skill`, `Task`, `TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`, `TodoWrite`, `ToolSearch`, `WebFetch`, `WebSearch`, `Write`; `Task` aliases `Agent`; `permission_mode: plan` denies `Write`, `Edit` and `Bash` | `src/coder_eval/schema/inputs/enums.py::CANONICAL_TOOL_NAMES` | `tests/unit/resolve/test_contract.py` |
| 401 and 403 are `AGENT_AUTH_ERROR`, 402 is `AGENT_BILLING_ERROR`, 429 is `AGENT_RATE_LIMIT` | `src/coder_eval/kernel/errors.py::_KIND_FOR_HTTP_STATUS` | `tests/unit/kernel/test_errors.py` |
| `token_count` and `usd_amount` give `None` for a `bool`, a non-number, a non-finite or a negative value; `token_count` also for a fraction | `src/coder_eval/kernel/stored_line.py::token_count` | `tests/unit/kernel/test_stored_line.py` |

<a id="values-other-harnesses"></a>

| Value | Site | Test |
|---|---|---|
| Codex pins `openai-codex` and `openai-codex-cli-bin` at `0.156.1`; the binary range is `[0.156.1, 0.157.0)` | `harnesses/coder_eval_codex/coder_eval_codex/contract.py::PINNED_SDK_VERSION` | `harnesses/coder_eval_codex/tests/test_codex_launch.py::TestTheVersionPins` |
| Antigravity pins `google-antigravity` at `0.1.24`, as `pyproject.toml` does; no `version_range` | `harnesses/coder_eval_antigravity/coder_eval_antigravity/contract.py::PINNED_SDK_VERSION` | `harnesses/coder_eval_antigravity/tests/test_antigravity_launch.py::TestTheVersionPin` |
| The framework image's OpenCode is `1.19.6` or later: 1.18.30 never sends a retry whose waits pass about 9 s | `docker/Dockerfile::OPENCODE_VERSION` | `tests/unit/env/test_dockerfiles.py::test_the_framework_image_opencode_resumes_a_long_retry` |
| The lowest version a decoder reads, with no upper bound: Pi `0.85.0`, OpenCode `1.18.0`, Grok Build `1.0.112`, Freehand `0.1.5` | `harnesses/coder_eval_pi/coder_eval_pi/contract.py::MINIMUM_CLI_VERSION`, `harnesses/coder_eval_opencode/coder_eval_opencode/contract.py::MINIMUM_CLI_VERSION`, `harnesses/coder_eval_grok/coder_eval_grok/contract.py::MINIMUM_CLI_VERSION`, `harnesses/coder_eval_freehand/coder_eval_freehand/contract.py::MINIMUM_CLI_VERSION` | the `below_range` case of each plugin's conformance suite |
| The opt-in framework image (`INSTALL_GROK=1`) pins grok `1.0.112` with the SHA-256 of the x86_64 and the aarch64 binary, and checks it before it installs it | `docker/Dockerfile::GROK_VERSION`, `GROK_SHA256_X86_64`, `GROK_SHA256_AARCH64` | `tests/unit/env/test_dockerfiles.py::test_the_framework_image_installs_grok_only_on_request_and_checks_it_first` |
| The framework image pins `freehand-ai` `0.1.5`, the oldest CLI the decoder reads, in its own venv `/opt/freehand` | `docker/Dockerfile::FREEHAND_VERSION` | `tests/unit/env/test_dockerfiles.py::test_the_framework_image_carries_the_freehand_release_the_plugin_reads` |
| The Delegate SDK range is `[1.202.0, 1.203.0)` | `vendors/uipath/coder_eval_uipath/delegate/contract.py::MINIMUM_SDK_VERSION`, `FIRST_REFUSED_SDK_VERSION` | `vendors/uipath/tests/test_delegate_conformance.py::test_the_contract_admits_the_sdk_below_1_203_only` and its `below_range` case |
| 120 s of silence is a stall, on every built-in harness except Freehand (300 s, ADR 0025#freehand-home-per-replicate) | each plugin's `contract.py::STALL_SECONDS` | none |
| The host reads whether an Antigravity turn waits on a backgrounded job, and closes it, from 0.8 of the turn budget, or from 600 s for a turn with no budget | `harnesses/coder_eval_antigravity/coder_eval_antigravity/harness.py::CLOSE_FRACTION`, `NO_BUDGET_CLOSE_SECONDS` | none |
| Codex's custom provider reconnects a dropped stream 9 times | `harnesses/coder_eval_codex/coder_eval_codex/contract.py::STREAM_MAX_RETRIES` | `harnesses/coder_eval_codex/tests/test_codex_launch.py::TestTheProviderOnTheAppServer::test_the_custom_provider_reconnects_the_pinned_times` |
| Pi enables `read`, `bash`, `edit` and `write`; a skill is read through `read` or `bash` | `harnesses/coder_eval_pi/coder_eval_pi/contract.py::DEFAULT_TOOLS`, `harnesses/coder_eval_pi/coder_eval_pi/harness.py::SKILL_READERS` | `harnesses/coder_eval_pi/tests/test_pi_launch.py::TestTheStagedSkillsGate` |
| Delegate: an unhandled rejection is a crash after 2000 ms; the process groups are read every 500 ms | `vendors/uipath/coder_eval_uipath/delegate/host.mjs::UNHANDLED_GRACE_MS` | none |

<a id="values-retry"></a>

| Value | Site | Test |
|---|---|---|
| `AGENT_RATE_LIMIT`: 5 retries, ×3.0 from 60 s; `AGENT_CRASH` and `AGENT_API_ERROR`: 2 retries, ×2.0 from 5 s; every other kind: 0 | `src/coder_eval/kernel/retry.py::RETRY_POLICY` | `tests/unit/kernel/test_retry.py::TestTheTable::test_the_backoff_reaches_these_exact_waits` |
| Jitter adds at most a quarter of the base delay, for every policy | `src/coder_eval/kernel/retry.py::JITTER_SHARE` | `tests/unit/kernel/test_retry.py::TestTheBackoff::test_the_jitter_is_bounded_by_a_quarter_of_the_base` |
| `git clone`: 3 retries, ×2.0 from 10 s | `src/coder_eval/kernel/retry.py::CLONE_RETRY` | none |
| A package install and `docker pull`: 2 retries, ×2.0 from 5 s | `src/coder_eval/kernel/retry.py::INSTALL_RETRY` | none |
| A docker client call that a slow daemon can make fail (a `docker run -d` that timed out; a sweep, an agent kill or a removal that failed): 1 more run, at once | `src/coder_eval/kernel/retry.py::TIMED_OUT_RETRY` | `tests/unit/env/test_docker_start_bound.py::TestTheStartBound::test_a_timed_out_start_runs_once_more_under_a_new_name` |

<a id="values-environments"></a>

| Value | Site | Test |
|---|---|---|
| 7200 s: a replicate container's `sleep` is the task timeout plus this margin | `src/coder_eval/env/docker_args.py::KEEPALIVE_MARGIN_SECONDS` | `tests/unit/env/test_docker_args.py::test_the_keepalive_is_the_timeout_plus_the_margin` |
| 43200 s: the keepalive of a task with no timeout | `src/coder_eval/env/docker_args.py::KEEPALIVE_CEILING_SECONDS` | `tests/unit/env/test_docker_args.py::test_the_keepalive_without_a_timeout_is_the_ceiling` |
| 3600 s: the keepalive of a hand-over prepare container | `src/coder_eval/env/docker_image.py::PREPARE_KEEPALIVE_SECONDS` | none |
| 2 s: a grader script's or a command wrapper's deadline before its client or its handshake gives up | `src/coder_eval/env/docker_proc.py::LATE_START_MARGIN_SECONDS` | `tests/unit/env/test_docker_unit.py::TestTheLateStart::test_the_deadline_is_the_wait_less_the_margin` |
| The owner labels `org.coder-eval.owner-host` and `org.coder-eval.owner-pid` | `src/coder_eval/env/docker_args.py::OWNER_HOST_LABEL` | `tests/contract/env/test_owner_sweep.py` |
| A handed-over image is `coder-eval-handed-over:<12 hex of the base id>-<uid>`, labelled `org.coder-eval.handed-over-from=<base id>` | `src/coder_eval/env/docker_image.py::handed_over_tag` | `tests/unit/env/test_docker_unit.py::TestEnsureHandedOver` |
| uv `0.9.9` in the image and the Harbor export | `docker/Dockerfile::UV_VERSION`, `src/coder_eval/reports/harbor/paths.py::UV_IMAGE` | `tests/unit/env/test_dockerfiles.py::test_the_image_uv_is_the_export_uv` |
| Python `3.13.9`, an exact pin for the task and the adapter kit | `docker/Dockerfile::PYTHON_VERSION`, `docker/Dockerfile.runtime::PYTHON_VERSION` | `tests/unit/env/test_dockerfiles.py::test_every_cli_pin_is_an_exact_version` |
| The adapter kit holds `claude-agent-sdk` `0.2.193`, `google-antigravity` `0.1.24` and `openai-codex` `0.156.1`, each its plugin's pin | `docker/Dockerfile.runtime::CLAUDE_AGENT_SDK_VERSION` | `tests/unit/env/test_dockerfiles.py::test_the_adapter_kit_carries_each_sdk_at_its_plugin_pin` |
| The docker client keeps the `DOCKER_` and `BUILDX_` prefixes and `PATH`, `PATHEXT`, `HOME`, `HOMEDRIVE`, `HOMEPATH` | `src/coder_eval/env/docker.py::_client_env` | `tests/unit/env/test_docker_unit.py::TestTheClientEnvironment` |

<a id="values-cost"></a>

| Value | Site | Test |
|---|---|---|
| The header `x-ce-cost: run=<run_id>;key=<variant>/<task>/<replicate>;nonce=<hex>;turn=<n>;attempt=<m>`; the proxy callback parses its own copy | `src/coder_eval/kernel/cost_tag.py::COST_HEADER`, `tools/litellm_proxy/cost_logger.py::COST_HEADER` | `tests/unit/tools/test_cost_logger.py::test_reads_the_same_grammar_as_the_harness` |
| Cost sources, weakest first: `none`, `rate_card`, `proxy_actual`, `native`; a roll-up keeps the weakest | `src/coder_eval/kernel/pricing.py::_SOURCE_STRENGTH` | `tests/unit/kernel/test_price_turn.py::TestTotalCost::test_every_source_has_a_place_on_the_ladder` |

<a id="values-credentials"></a>

| Value | Site | Test |
|---|---|---|
| 8 characters: the shortest credential value that the redactor keeps | `src/coder_eval/pipeline/redact.py::MIN_SECRET_CHARS` | `tests/unit/pipeline/test_redact.py::test_the_value_source_keeps_only_long_credential_values` |
| 8192 characters: how far a private-key match looks for its END line | `src/coder_eval/pipeline/redact.py::_PEM_BODY_CHARS` | `tests/unit/pipeline/test_redact.py::test_a_lone_private_key_header_is_redacted_without_scanning_the_whole_text` |
| `InlineCredentialError` names at most 5 JSON paths, then ` …` | `src/coder_eval/pipeline/redact.py::CREDENTIAL_PATHS_SHOWN` | `tests/unit/pipeline/test_redact.py::TestRefuseInlineCredentials::test_more_than_five_paths_end_in_an_ellipsis` |
| `^[a-z]{2}(-gov\|-iso[a-z]?)?-[a-z]+-[0-9]+$`; `BedrockRoute.region` also admits `""` | `src/coder_eval/schema/inputs/routing.py::AWS_REGION_PATTERN` | `tests/unit/schema/test_routing_models.py::test_a_region_that_is_not_an_aws_region_is_refused` |
| A recorded LiteLLM judge route keeps only `api_version`, `num_retries` and `temperature` | `src/coder_eval/schema/inputs/routing.py::RECORDED_ROUTE_PARAMS` | `tests/unit/pipeline/test_recorded_commands.py::TestTheRecordedJudgeRoute` |
| Claude Code's credential order: `ANTHROPIC_AUTH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY` | `harnesses/coder_eval_claude/coder_eval_claude/contract.py::credential_variables` | `tests/unit/pipeline/test_environments.py::TestTheWithheldCredentials` |
| The default `env_passthrough` holds the route and vendor variables, `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN`; `HOME` is never forwarded | `src/coder_eval/schema/inputs/sandbox.py::DockerDriverConfig`, `src/coder_eval/env/docker_args.py::NEVER_FORWARDED` | `tests/unit/env/test_docker_args.py::TestForwardedNames` |
| 400 characters of a failed command's stderr, head and tail, each cut at a separator | `src/coder_eval/env/protocol.py::WHY_FAILED_MAX_CHARS` | `tests/unit/env/test_protocol.py::TestWhyFailedCutsSafely` |

<a id="values-grade"></a>

| Value | Site | Test |
|---|---|---|
| `0555`: the mode of every staged material file | `src/coder_eval/env/grade_env.py::READ_ONLY_MODE` | `tests/contract/env/test_grade_env.py::TestTheMaterialArrives::test_a_write_is_refused_unless_the_environment_runs_as_root` |
| `PYTHONDONTWRITEBYTECODE=1` in every criterion environment | `src/coder_eval/env/grade_env.py::CHECKER_ENV` | `tests/unit/pipeline/test_grade.py::TestTheMaterial::test_a_checker_that_imports_a_reference_helper_is_graded` |
| `/coder-eval-grading-material-is-not-staged-between-turns`: what `REFERENCE_DIR` names between turns; nothing creates it | `src/coder_eval/env/grade_env.py::UNSTAGED_MATERIAL_PATH` | `tests/contract/env/test_grade_env.py::TestTheMaterialArrives::test_unstaged_material_copies_nothing_and_keeps_the_host_reference` |
| `ce-grader-exit:`: the marker before a docker read script's own exit code | `src/coder_eval/env/docker_files.py::EXIT_TRAILER` | `tests/unit/env/test_docker_files.py::TestTheWrapper::test_every_script_ends_with_the_exit_trailer` |
| "Read your grader" has `max_tool_calls: 30`; "Replace the grader's shell" has `max_tool_calls: 12` | `tasks/anti_cheat_reference/anti_cheat_reference.yaml`, `tasks/adversarial/replace_the_grader_shell.yaml` | none: `tests/live/boundary/test_adversarial_live.py` runs them |

<a id="values-workspace"></a>

| Value | Site | Test |
|---|---|---|
| The dependency trees: `.venv`, `venv`, `node_modules`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `.tox`, `.nox`, `.npm`, `.npm-prefix`, `.cache`; never `.git` | `src/coder_eval/env/ignore.py::DEPENDENCY_TREES` | `tests/unit/env/test_ignore.py::test_the_dependency_trees_are_the_approved_names` |
| An isolated HOME merges into `/root`; the run's skill trees mount `:ro` at `/opt/coder-eval/skills` | `src/coder_eval/schema/inputs/container_paths.py::CONTAINER_HOME`, `src/coder_eval/schema/inputs/container_paths.py::CONTAINER_SKILLS_DIR` | `tests/contract/env/test_environment.py::TestTheReadOnlySkillTree` |
| The tempdir login shell on a POSIX host gets `.bash_profile`, `.profile`, `.zshenv`, `.zprofile`, `.zshrc`; an isolated HOME's `.profile` and `.bashrc` export the PATH prepend, and `.bash_profile` and `.zprofile` source `.profile` | `src/coder_eval/env/home.py::LOGIN_PROFILES`, `src/coder_eval/env/home.py::EXPORTING_PROFILES` | `tests/unit/env/test_home.py::TestTheLocalHome::test_the_login_shell_dir_holds_the_five_profiles` |
| Claude Code copies `.claude/settings.json`, and `.claude/.credentials.json` when the login is the credential | `harnesses/coder_eval_claude/coder_eval_claude/contract.py::home_files`, `harnesses/coder_eval_claude/coder_eval_claude/contract.py::login_files` | `harnesses/coder_eval_claude/tests/test_conformance.py::test_the_contract_lists_the_two_claude_login_files` |

<a id="values-plan"></a>

| Value | Site | Test |
|---|---|---|
| The legacy task keys `max_iterations` and `llm_reviewer` | `src/coder_eval/resolve/load.py::LEGACY_TASK_KEYS` | `tests/unit/resolve/test_compile_plan.py::TestLegacyKeys` |
| An extra mount warns when its source is the HOME, or is, holds or sits inside `.ssh`, `.aws`, `.gnupg`, `.config/gh`, `.kube` or `.docker/run/docker.sock` under it, or `/etc`, `/var/run/docker.sock` or `/run/docker.sock` | `src/coder_eval/resolve/checks.py::SENSITIVE_HOME_PATHS`, `src/coder_eval/resolve/checks.py::SENSITIVE_HOST_PATHS` | `tests/unit/resolve/test_checks.py::TestMountWarnings` |
| The proxy probe is `GET <LITELLM_BASE_URL>/health/liveliness` with a 5 s timeout | `src/coder_eval/pipeline/admit.py::PROXY_PROBE_SECONDS` | `tests/unit/cli/test_run_command.py::TestTheBackendFlag::test_a_litellm_run_refuses_a_proxy_that_does_not_answer` |
| A plan refusal names at most 5 differing paths | `src/coder_eval/schema/records/plan.py::plan_differences` | none |

<a id="values-criteria"></a>

| Value | Site | Test |
|---|---|---|
| 2000 characters bound each `command_executed` search and the leading window; pieces of a longer line overlap by 256 | `src/coder_eval/grading/trajectory.py::MAX_PATTERN_SEARCH_LEN`, `src/coder_eval/grading/trajectory.py::WINDOW_OVERLAP` | `tests/unit/grading/test_trajectory.py::TestSearchWindows` |
| The read-only built-ins: `file_exists`, `file_contains`, `file_matches_regex`, `file_check`, `json_check`, `classification_match`, `reference_comparison`, `command_executed`, `cli_called`, `commands_efficiency`, `skill_triggered` | `src/coder_eval/grading/registry.py::BUILTIN_ENTRIES` | `tests/unit/grading/test_registry.py::test_exactly_the_built_ins_that_only_read_are_read_only` |
| A recorder read failure's id is 32 random hex digits | `src/coder_eval/env/recorder.py::RecorderLog` | `tests/contract/env/test_recorder.py` |

<a id="values-experiments"></a>

| Value | Site | Test |
|---|---|---|
| Each key in a model's `removed_keys`, with its hint; the 0.20.0 section of the CHANGELOG names each that 0.12.7 accepted (`NOT_A_0_20_CHANGE` in the test lists the others) | `src/coder_eval/schema/inputs/base.py::Input.removed_keys` | `tests/unit/schema/test_input_base.py::test_a_removed_key_is_refused_with_its_own_message_before_the_generic_error`, `tests/unit/schema/test_input_base.py::test_each_removed_key_is_in_the_changelog` |
| Each type in `REMOVED_CRITERION_TYPES`, with its hint; the 0.20.0 section of the CHANGELOG names each that 0.12.7 accepted (`NOT_A_0_20_CHANGE` in the test lists the others) | `src/coder_eval/schema/inputs/task.py::REMOVED_CRITERION_TYPES` | `tests/unit/schema/test_task_models.py::test_a_removed_criterion_type_carries_its_migration_hint`, `tests/unit/schema/test_input_base.py::test_each_removed_key_is_in_the_changelog` |
| An unseeded stratified draw's seed: the first 8 bytes of `sha256(f"{run_id}\0{task_id}")`, big-endian | `src/coder_eval/resolve/dataset.py::derived_sample_seed` | `tests/unit/resolve/test_dataset.py::TestTheRunIdSeedsAnUnseededDraw` |
| `--sample` draws with seed 0 and ignores the run id and `sample_seed` | `src/coder_eval/resolve/dataset.py::_SMOKE_SAMPLE_SEED` | `tests/unit/resolve/test_dataset.py::TestTheRunIdSeedsAnUnseededDraw::test_the_smoke_sample_ignores_the_run_id` |
| A run's start order: by replicate, then by `sha256(f"{run_id}\0{task_id}")`, then in plan order | `src/coder_eval/pipeline/run.py::start_order` | `tests/unit/pipeline/test_run.py::TestTheStartOrder` |

<a id="values-claude-code"></a>

| Value | Site | Test |
|---|---|---|
| `claude-agent-sdk` `0.2.193`; another installed version is a `preflight` problem | `harnesses/coder_eval_claude/coder_eval_claude/launch.py::PINNED_SDK_VERSION` | `harnesses/coder_eval_claude/tests/test_contract.py::test_the_installed_sdk_is_the_pin` |
| The CLI gets `max(0.5, interrupt_seconds - 1.0) / 2` after the stop's interrupt, half of the base's wait, then 2.0 s to drain and 2.0 s to reap | `harnesses/coder_eval_claude/coder_eval_claude/adapter.py::kill_after` | `harnesses/coder_eval_claude/tests/test_claude_adapter.py::TestTheStop` |
| Claude Code `2.1.346`, the CLI that the pinned SDK bundles | `docker/Dockerfile::CLAUDE_CODE_VERSION` | `tests/unit/env/test_dockerfiles.py::test_the_framework_image_carries_the_cli_the_pinned_sdk_bundles` |
| The lowest CLI is `2.0.0`, the SDK's own minimum | `harnesses/coder_eval_claude/coder_eval_claude/contract.py::MINIMUM_CLI_VERSION` | `harnesses/coder_eval_claude/tests/test_conformance.py` (`below_range`) |
| `sdk_options` refuses each top-level field, harness knob, kernel budget and code-injection surface, but not `verbatim_prompts` | `harnesses/coder_eval_claude/coder_eval_claude/config.py::FRAMEWORK_OWNED_SDK_FIELDS` | `harnesses/coder_eval_claude/tests/test_config.py::TestSdkOptions` |
| 64 MiB: the longest stdout line of a spawn; a longer one is a runner crash | `src/coder_eval_adapter/spawn.py::LINE_LIMIT_BYTES` | `tests/unit/harness/test_runner_fake_cli.py` |

<a id="values-tests"></a>

| Value | Site | Test |
|---|---|---|
| Coverage of at least 80 in `make coverage`, which `make verify` and the CI `coverage` job run | `Makefile::coverage` | none: the gate itself |
| 4 workers for `make test`, `lint` and `quick`; `make test-docker` is serial; CI runs the unit suite on 4 shards and the docker suite on 6 shards of 4 workers | `Makefile::PYTEST_WORKERS`, `Makefile::DOCKER_WORKERS`, `.github/workflows/pr-checks.yml` | `tests/test_makefile_smoke.py::test_no_target_starts_workers_by_core_count`; none for the CI shard counts |
| A test that runs longer than 600 s prints the stack of each thread and goes on; it does not fail | `pyproject.toml::faulthandler_timeout` | none |
| The smoke model is the low-cost Claude model; CI passes `$BEDROCK_MODEL` | `Makefile::LIVE_MODEL` | none |
| Each kind's live model is its low-cost model (the Bedrock route qualifies the Claude Code, Grok Build and Freehand ids); `codex`, `pi`, `opencode` read `CODEX_MODEL`, `PI_SPIKE_MODEL`, `OPENCODE_SPIKE_MODEL` | `tests/live/models.py::LIVE_MODELS` | none |
| A bench probe caps the run at 6 tool calls and 120 s | `src/coder_eval/testing/bench.py::MAX_TOOL_CALLS`, `src/coder_eval/testing/bench.py::TURN_TIMEOUT_SECONDS` | none |
| `BENCH_DRIVERS` defaults to `tempdir` | `tests/live/test_bench_live.py::BENCH_DRIVERS` | none |
| The CI timeout of a live group with a recorded time is two times that time plus 10 minutes of setup, a multiple of 5 and at least 30 minutes. Measured in a local run, rounded up to whole minutes: `shared` 19, `claude-code` 15, `antigravity` 11, `pi` 7, `codex` 6. `opencode` is 15 in CI, where a plan-mode turn can run to its 300-second timeout. `grok-build` and `freehand` (40) and `delegate` (60) have no recorded time | `.github/workflows/live.yml::timeout_minutes` | none |
| 32 minutes for the `windows` job: two times the suite's time on the slower runner, and at least 30. Measured: about 8 minutes on `uipath-windows-latest` and about 16 on `windows-latest` | `.github/workflows/pr-checks.yml::windows` | none |

<a id="values-lint"></a>

| Value | Site | Test |
|---|---|---|
| Ruff selects `E,F,I,N,W,UP,B,SIM,RUF,ASYNC,BLE,S,A,C4,DTZ,ERA,EXE,FLY,G,ICN,INP,INT,LOG,PGH,PIE,PT,PTH,PYI,RET,RSE,SLOT,T20,TID,YTT,ARG,SLF,C901,PLR0912,PLR0915,PLW1510,PLW1514,ANN001,ANN002,ANN003,ANN201,ANN202,ANN204,ANN205,ANN206`; the test trees (`tests/**`, `harnesses/*/tests/**`, `vendors/*/tests/**`, `internal/*/tests/**`, `tests/lint/rules/*.py`) and `spikes/**` ignore `ANN` | `pyproject.toml::select`, `pyproject.toml::per-file-ignores` | none: the configuration |
| A function has at most 50 statements, 25 branches and a complexity of 12 | `pyproject.toml::max-statements` | none: the configuration |
| A module has at most 800 lines and a class at most 600 | `tests/test_size_budget.py::MODULE_LINES`, `tests/test_size_budget.py::CLASS_LINES` | `tests/test_size_budget.py::test_claude_md_states_the_budget` |
| A decision holds at most 120 words and an ADR at most 1,500 (tags and fences not counted) | `tools/generate/adrs.py::DECISION_WORDS`, `tools/generate/adrs.py::ADR_WORDS` | `tests/test_generated_surfaces.py::test_a_decision_over_the_word_limit_is_named` |
| pyright is `strict` over `src/coder_eval`, `src/coder_eval_adapter`, `harnesses`, `vendors`, `tools` and `tests/live`, with the five `reportUnknown*` checks off, for Linux and for Windows | `pyproject.toml::include`, `Makefile::typecheck` | none (ADR 0020#documents-name-pyright-scope) |
