---
description: >-
  Complete Coder Eval reference — every CLI command and flag, configuration
  layers and -D overrides, environment variables, run outputs, and reports for
  evaluating AI coding agents.
---

# Coder Eval User Guide

This page is the reference for the commands, the configuration and the output. For an
introduction, start with the [tutorials](tutorials/README.md). For the task file, read the
[Task Definition Guide](TASK_DEFINITION_GUIDE.md).

## Table of Contents

- [CLI Commands](#cli-commands)
- [API Routing & Benchmarking](#api-routing--benchmarking)
- [Output Structure](#output-structure)
- [Suite Thresholds & Classification Metrics](#suite-thresholds--classification-metrics)
- [Environment Variables](#environment-variables)
- [Troubleshooting](#troubleshooting)

## CLI Commands

### `coder-eval init` — create a task or experiment

```bash
coder-eval init                  # prompt for task or experiment
coder-eval init task             # write tasks/<task_id>.yaml
coder-eval init experiment       # write experiments/<experiment_id>.yaml
coder-eval init task -o out.yaml # write to an explicit path
```

`init` prompts for the fields of a task or experiment YAML file, checks the result against
the schema and the run-store ID rules, and writes the file with an exclusive create. It refuses
to overwrite an existing file or follow a symlink at the target path. The task flow offers
three starter criteria: `file_exists`, `file_contains` (one substring per prompt, blank line
to finish), and `run_command`. A blank agent type, blank initial prompt (when the agent type
is blank), or blank sandbox driver omits that field so the task inherits it from the
experiment.

| Argument / Flag | Description |
| --- | --- |
| `[task\|experiment]` | What to create. Prompts when omitted. |
| `--output, -o` | Output YAML path. Defaults to `tasks/<task_id>.yaml` or `experiments/<experiment_id>.yaml`. |

The Claude Code plugin skill `/coder-eval:init` is separate: it scans a repository inside
Claude Code and scaffolds a task directory with a starter task.

### `coder-eval run` — execute evaluations

```bash
coder-eval run                              # all tasks (discovers tasks/ recursively in a source checkout)
coder-eval run tasks/hello_date.yaml        # a single task
coder-eval run tasks/*.yaml --max-parallel 3  # multiple, 3 concurrent
coder-eval run tasks/hello_date.yaml --stream full  # live LLM output
```

| Flag | Description |
| --- | --- |
| `--max-parallel, -j` | Concurrent tasks (default: 1). |
| `--preservation-mode` | Sandbox persistence: `NONE` / `MOVE_ON_WRITE` / `DIRECT_WRITE`. The default comes from the driver (docker → `DIRECT_WRITE`, else `MOVE_ON_WRITE`). An explicit value always wins. |
| `--run-dir` | Custom [run directory](GLOSSARY.md#run-directory) (default: a timestamped directory in `runs/`). |
| `-D path=value` / `--set` | Override a resolved task-config field under `agent`, `run_limits` or `sandbox`, e.g. `-D run_limits.max_tool_calls=30 -D agent.permission_mode=plan -D agent.sdk_options.effort=high` (Claude Code). Repeatable. The value is validated against the schema. Use it to set the permission mode, the tool-call and timeout limits, the token and USD budgets, the tools, the plugins and the SDK options. |
| `--model, -m` | Shorthand for `-D agent.model=…`. |
| `--driver` | Shorthand for `-D sandbox.driver=…` (`tempdir` or `docker`). |
| `--type, -T` | Override the agent type for all tasks (`claude-code`, `codex`, `antigravity`, `opencode`, `pi`, `grok-build`, `freehand`, `none`, or a plugin kind). |
| `--repeats` | Run each `(task, variant)` N times (≥1). Overrides the experiment's and the [variant](GLOSSARY.md#variant)'s `repeats:`. Each run is one [replicate](GLOSSARY.md#replicate). See [Replicates](#replicates). |
| `--resume` | Continue an interrupted run in `--run-dir`. See [Resuming a run](#resuming-a-run). |
| `--retry-errors` | With `--resume` only. Execute again every row that the run reports as an error (an infrastructure error included). The old records move to `<NN>.retried-<n>/` beside the replicate. |
| `--allow-host-grading` | With `--resume` only. Grade an executed `driver: docker` row on this host instead of in a container of the task's own image (the default). The grade records that it ran on the host. |
| `--junit-xml` | Write a JUnit XML report of the task results to this path. |
| `--sample N` | For dataset-backed tasks, run a fixed-seed random sample of N rows. See [Bring Your Own Dataset](DATASETS.md). |
| `--sample-per-stratum N` | For dataset-backed tasks, keep up to N rows per stratum. `--sample` overrides it. Each new run draws again, and `--resume` keeps the run's draw, unless the task sets `dataset.sample_seed`. |
| `--include-skipped` | Also run tasks marked `skip: true` in their YAML. |
| `--strict` | Refuse the legacy task keys `max_iterations` and `llm_reviewer`, and an agent field or a run limit that the task's [harness](GLOSSARY.md#harness) cannot honour. Without it, the run ignores each of them with a warning and records it in `plan.json` (`tasks[].ignored`). With it, a task file that sets one of them is refused, and the run records it as an error row. `plan` takes it too. A later release removes this lenient default, and then the run refuses these inputs as `--strict` does. |
| `--tags, -t` | Only run tasks that match any of these tags (comma-separated). The filter reads the tags in each task file before it validates the file, so a task file that the filter drops does not become an error row. A file whose tags cannot be read is not dropped by the filter: the plan refuses it, and it becomes an error row. |
| `--exclude-tags` | Skip tasks that match any of these tags (comma-separated). |
| `--experiment, -e` | Experiment definition YAML for a multi-variant comparison (default: the packaged default experiment). |
| `--log-file` | Also write the log to this file. |
| `--backend, -b` | API backend: `direct`, `bedrock` or `litellm` (default: the `API_BACKEND` variable). |
| `--stream, -s` | Stream the agent events to the terminal: `full` or `minimal` (turn-level only). |
| `--verbose, -v` | `-v`: DEBUG logging from coder-eval and its plugins. `-vv`: DEBUG from every library. |
| `--format` | Only `harbor`: copy the single replicate's [ATIF](GLOSSARY.md#atif) [trajectory](GLOSSARY.md#trajectory) `trajectory.json` to the run directory's root. |
| `--workspace-dir` | Run the single resolved task's agent in place at this absolute path. It is for a Harbor agent. It is refused for `driver: docker`. |

The 0.12.7 options `--logging-dir` and `--artifacts-dir` are refused (exit 2). Use `--run-dir` for
the records or `--log-file` for the log, and `--workspace-dir` for the agent's workspace.

A task file that the plan refuses does not stop the run. The run plans and runs every other
file, and records the refused file as one `ERROR` row per variant (outcome `REFUSED`) with the
refusal text; the end of the run counts them. The start of the run prints each refusal in full.
Run `coder-eval plan <file>` with the run's `-e`, `--strict`, `-D`, `-T`, `-m`, `--driver`, `-b` and
`--repeats` options to see them again; a refusal of a `skip: true` task that only `--include-skipped`
plans shows only in the run. The run still stops when a
task file, directory or glob that you name matches no task file, the experiment does not load, an
option is wrong, two task files have the same id, or no other file plans (every file is refused,
skipped or filtered out).

**Run-time caps are not CLI flags.** The turns, the timeouts and the token and USD budgets
are fields under `run_limits:` in the task YAML. On the command line, set them with
`-D run_limits.<field>=<value>`, e.g. `-D run_limits.max_usd=2.50`. The fields are in the
[`RunLimits` reference](TASK_REFERENCE.md#runlimits).

### `coder-eval execute` — run without grading

```bash
coder-eval execute tasks/hello_date.yaml                    # run, record, score nothing
coder-eval execute tasks/*.yaml --run-dir ./my-run -j 3
```

`execute` is `run` without the grade phase. The two commands share one implementation. Each
task executes normally, and its records land in the replicate directory. No line is written
to `grades.jsonl`, so the row is `NOT_GRADED`. `NOT_GRADED` is its own reporting category, and
it is excluded from both sides of every pass rate.

Use it when a different tool owns the verdict, or to separate one expensive agent run from
the grading that you want to change later. Grade the results later with
[`coder-eval evaluate`](#coder-eval-evaluate--grade-without-running-an-agent) or
`coder-eval run --resume`.

**Only the verdict is withheld, never the facts of the run.** A crash, a timeout or a budget
breach is recorded as the execution outcome, and the command exits non-zero, as under `run`.

`post_run` runs under `execute` too. No grade runs there, so it runs after the agent, before
the workspace is preserved. Thus `artifacts/` and a later detached grade see the tree that
`post_run` left. Under `run` it runs after the grade. The result of each command is in
`execution.json` (`post_run`).

`execute` has no `--junit-xml` and no `--allow-host-grading`. It refuses a simulated dialog
task, because the dialog checks its criteria between turns. Run a dialog task with
`coder-eval run`.

### Resuming a run

`--resume` continues an interrupted run. It does not pay again for work that is done. It
requires `--run-dir`.

The resume reads each replicate's records:

| On disk | `run --resume` | `execute --resume` |
| --- | --- | --- |
| No `execution.json`, or a torn one | execute again | execute again |
| `execution.json` and no grade | **grade a copy of `artifacts/`** | done |
| `execution.json` and a grade | done | done |
| A row in an error bucket, with `--retry-errors` | execute again | execute again |

**Resume does not retry failures.** A replicate counts as done when it has an execution
record, failed or not. `--retry-errors` executes again each row that the run reports as an
error or an infrastructure error (a crash, a build failure). It moves the old replicate to
`<NN>.retried-<n>/` first, so its records are kept. A row that failed its criteria, timed out or
went over a budget is not an error, and is not run again. Every selected row is retired before
the first one runs, so an interrupted `--retry-errors` run shows the rows it did not reach as not
started; their old records are in `<NN>.retried-<n>/`, and the next `--resume` runs them.

`run --resume` grades an executed row against the trajectory and the workspace that are
already on disk. It does not run the agent again. That is the reason to split the two
commands:

```bash
coder-eval execute tasks/*.yaml --run-dir ./r            # the expensive half
coder-eval run     tasks/*.yaml --run-dir ./r --resume   # grades what execute left
```

A row that failed its build (`BUILD_FAILED`) is not graded.

A row of a refused task file stays an error on resume. After you fix the file, start a new run,
because the plan changed.

**The plan must not change.** The resume compiles the plan again and compares it with the
stored `plan.json`. A run directory compiled from a different plan is refused, and the refusal
names the fields that differ. The plan records each task file by its real directory and its
own name, so another spelling of the same file (relative, absolute, from another directory,
through a directory link) is not a change. A link to the task file itself keeps its own name,
so its relative references resolve from the link's directory. To grade an
old run with an edited task file, use `coder-eval evaluate <task.yaml> <run_dir>`.

**A stratified sample is resumable.** When the task does not set `dataset.sample_seed`, the run
id seeds a stratified sample (`--sample-per-stratum` or `dataset.sample_per_stratum`), so
`run --resume` draws the same rows as the run it continues. A new run has a new run id, so it draws again,
unless its `--run-dir` name has the run-id shape: that name is then the run id, so the run draws the same rows.
`coder-eval evaluate` compiles with a new run id, so set `dataset.sample_seed`, or use
`--sample N` (which has a fixed seed), before you re-grade a stratified run with it.

<a id="coder-eval-plan--validate-tasks"></a>

### `coder-eval plan` — resolve tasks without running them

```bash
coder-eval plan                # all tasks under tasks/ in a source checkout
coder-eval plan tasks/*.yaml   # specific tasks
```

`plan` resolves the task files and runs nothing. For each replicate, it shows the resolved
agent config and the layer that set each field, the harness contract check, the routes, the
pricing, the offered skills and the warnings. It exits non-zero when a task asks for
something the run cannot honour, for example an agent field that the chosen harness does not
support (see [Run-Limit Parity](agents/HARNESS_PARITY.md)).

| Flag | Description |
| --- | --- |
| `--experiment, -e` | Experiment definition YAML to resolve the variants against (default: the packaged default experiment). |
| `--strict` | Refuse the legacy task keys and the agent fields and run limits that the harness cannot honour, instead of a warning. |
| `-D`, `--model, -m`, `--driver`, `--type, -T`, `--backend, -b`, `--repeats` | As for `run`: the plan shows what `run` with the same options resolves. |

<a id="coder-eval-evaluate--test-criteria-without-an-agent"></a>

### `coder-eval evaluate` — grade without running an agent

There are three shapes:

```bash
# 1. Grade a directory against a task (no agent runs)
coder-eval evaluate tasks/hello_date.yaml ./my_solution

# 2. Re-grade one finished replicate — including one that `execute` left ungraded
coder-eval execute  tasks/hello_date.yaml --run-dir ./r
coder-eval evaluate ./r/default/hello_date/00

# 3. Re-grade every executed replicate of a run
coder-eval evaluate ./r
```

**Run-directory mode** reads the task from the run's own `plan.json`, not from the YAML.
Thus the grade describes the run that happened: the variant overrides, the `-D` flags and
the dataset rows are already in the plan. The stored trajectory is used too, so criteria
that read the agent's tool calls (`command_executed`, `skill_triggered`, judges with the
trajectory) score as they did during the run.

A re-grade appends one line to the replicate's `grades.jsonl`. The earlier lines stay as
history, and the last line is the current verdict. Then `evaluate` rebuilds `run.json` and
the reports, so you do not need to run `aggregate`.

`evaluate` grades one replicate at a time, prints each replicate's criteria table, then the
same ending as `run`, over the replicates it graded: the tally, the totals, the error groups,
`report: <run>/run.md` and the run directory as the last line. It exits `0` when every
replicate it graded passed; `1` when one failed or errored, a grade did not finish or was refused
(even when the stored row still shows an older pass), or it graded
nothing (for example a task file that plans none of the run's tasks). When it grades a run
directory, it exits `2` when you press Ctrl-C, after it saves what it has and rebuilds the reports;
`evaluate TASK DIR` stops with Python's interrupt.

A detached grade does not run `pre_run` or `post_run` again. The workspace is what the
execute phase left in `artifacts/`. When that workspace lost a tree that the task's
`env_packages` declare (`.venv` for `sandbox.python`, `node_modules` for `sandbox.node`), the
grade installs those packages again, in its copy of `artifacts/` only, so each detached grade
of such a row installs them again. `evaluate TASK DIR` does the same, with `--copy` and with
`--in-place`. A run that recorded its grade keeps the declared root trees in `artifacts/`, so
its detached grade normally installs nothing.

**A detached grade reads a copy of `artifacts/`.** `evaluate RUN_DIR` and `run --resume`
grade an unfiltered copy of `artifacts/` and remove it afterwards, so no
criterion writes into `artifacts/` through the workspace, and every detached grade after the
first recorded grade reads the same tree.

**A recorded grade prunes `artifacts/`.** When `evaluate RUN_DIR` or `run --resume` records a
grade, it removes from `artifacts/` each dependency and cache tree (`node_modules`, `.venv`,
`__pycache__`, `.npm-prefix` and the others) that the task does not declare, as the run does.
When you pass a task file, the trees that the stored task or your task declares stay. Thus
an undeclared tree that the agent made is not there for a later re-grade. A grade that is
refused or not recorded prunes nothing, and `--workspace DIR` never prunes `DIR`.

**A run directory is untrusted input.** A run directory is a shareable artifact: one machine
can execute and a different machine can grade. So the stored plan does not decide what runs
on your host:

- Before any environment starts, `evaluate` lists what the stored plan would do on this host:
  each [criterion](GLOSSARY.md#criterion) that is not a read-only check (a `run_command` by its command, a judge by
  what it spends on your credentials), each `env_packages` install that the grade will run
  again (`install env_packages <packages> into <tree> (the graded workspace <dir> has none)`),
  each piece of host material, and, for a container grade, the `docker run`. When the task
  puts a `mock_path_dirs` entry on the PATH, each registered workspace step (for example the
  `[uipath]` extra's `PluginToolsStep`) is listed too, because it runs with that PATH and can
  run a `uip` that the stored `artifacts/` holds. When the list
  is not empty, the grade is refused unless you pass `--allow-recorded-commands`. The
  message names `plan.json`, its digest and every line.
  When you pass a task file, the criteria are yours and this gate does not apply.
- A replicate that ran with `driver: docker` is graded **in a container of the recorded
  image**, over a copy of the stored `artifacts/`. Thus its criteria see the same paths and toolchain
  as during the run. This needs a docker daemon. A different image digest is refused.
  `--allow-host-grading` grades on this host instead. Use it on a machine with no docker, or
  for criteria that you know are portable. The grade records `where: host`, so it is never
  silently compared with a container grade. On the host, a workspace `.venv` whose `python`
  is only in the image is not used.
- A row that was not graded in the run (`coder-eval execute`, or a grade that failed) keeps
  its whole workspace in `artifacts/`, so `evaluate` and `run --resume` see every tree. A row
  that the run graded keeps no dependency or cache trees, except the root `.venv` when the
  task declares `sandbox.python` (the default) and the root `node_modules` when the task
  declares node packages (`sandbox.node.env_packages`). A re-grade of that row does not find a
  tree that the agent installed.

Pass a task file **over** a run directory to re-grade it with different criteria. The
trajectory and the workspace of the run that you already paid for are used again:

```bash
coder-eval evaluate tasks/hello_date.edited.yaml ./r/default/hello_date/00
```

A dataset suite's verdict uses the criteria and the `suite_thresholds` that its rows were graded
with. When the rows of a gated suite (one that declares `suite_thresholds`) were graded with
different criteria, the suite is `not evaluated`: `evaluate` prints this, and a later grading run
fails on it. Re-grade every row of the suite with one task file.

**In place or copy.** The two-argument form over a plain directory copies the directory into
a fresh sandbox, because criteria can change the target. The copy filters build output
(`node_modules`, `dist`, `build`, `.venv`). The grade installs a declared `env_packages`
tree into the copy again, but a criterion that reads other filtered output needs
`--in-place`. A run directory's `artifacts/` is always graded on an unfiltered copy, so no
criterion writes into it.

A plain directory has no trajectory and no stream. Without `--trajectory`, a gating
`command_executed`, `commands_efficiency` or `skill_triggered` criterion cannot run, so it
fails and the row fails. A `cli_called` criterion always fails on a plain directory. The
command logs a warning that names these criteria. Pass `--format harbor --trajectory FILE`, or
grade a stored run, which has its trajectory.

| Flag | Description |
| --- | --- |
| `--workspace` | Grade this directory instead of the run's own artifacts. One replicate's run directory only. |
| `--in-place / --copy` | Grade where the files are, or copy them first. For a plain directory only (default: copy). A run directory's `artifacts/` is graded on an unfiltered copy; both flags are refused for a run directory. |
| `--preserve / --no-preserve` | Move the sandbox artifacts to the run directory (default: preserve). Ignored for a run directory, whose graded copy is always removed, and when grading a plain directory in place. |
| `--run-dir` | Where the graded records land for a plain directory (default: a timestamped directory in `runs/`). A run directory keeps its grade in its own run. |
| `--allow-recorded-commands` | Accept what the run directory's own `plan.json` would do on this host. |
| `--allow-host-grading` | Grade a `driver: docker` run on this host instead of in a container of the task's own image. |
| `--format harbor` / `--trajectory` | Grade a plain directory with an ATIF `trajectory.json` from an agent phase that ran elsewhere. Needs the two-argument form. |
| `--verbose, -v` | `-v`: DEBUG logging from coder-eval and its plugins. `-vv`: DEBUG from every library. |

### `coder-eval report` — view results

```bash
coder-eval report runs/latest                 # view the latest run (markdown to stdout)
coder-eval report runs/latest -o summary.md   # export the markdown to a file
coder-eval report runs/latest --format html   # write run.html, the task pages and one variant.html per variant
coder-eval report runs/latest --format junit  # write <run-dir>/junit.xml
coder-eval report runs/latest --variant sonnet                         # view the page of one variant
coder-eval report runs/latest --variant sonnet --variant opus -f html  # write sonnet/variant.html and opus/variant.html
```

`run` already writes the reports. `report` shows or exports them later. It composes the index
from `rows.jsonl` and does not write `run.json`, so it works on a read-only run directory; use
`aggregate` to rebuild `run.json`. For the fields of the records it reads, see
[Output Structure](#output-structure) and the [record format](RECORD_FORMAT.md).

| Flag | Description |
| --- | --- |
| `--output, -o` | Write to a file instead of stdout. |
| `--format, -f` | `md` (default), `html` or `junit`. |
| `--variant ID` | Show the page of this variant only. Repeatable: each variant gets its own page, in the given order. With `-f html`, write `<variant>/variant.html` only. Not with `-f junit`. An unknown id exits 2. |

The 0.12.7 option `--rebuild` is refused (exit 2); `coder-eval aggregate <run dir>` rebuilds
`run.json` and the reports.

<a id="coder-eval-aggregate--rebuild-runjson-from-task-results"></a>

### `coder-eval aggregate` — rebuild `run.json`

```bash
coder-eval aggregate runs/<run-id>              # rebuild every row and the index in place
coder-eval aggregate runs/<run-id> --rederive   # replay every stream first
```

`aggregate` rebuilds each row from its replicate's records, then `run.json` and `run.md`. Use it
when the top-level summary is missing or old, or after you repaired a replicate's records. The
suite verdicts and the experiment statistics are part of `run.json` (in its tallies), so
`aggregate` rebuilds them too. It appends each row it rebuilt differently to `rows.jsonl`, so do
not run it while a `run` or `evaluate` writes the same directory; `coder-eval report` gives a
view of a run in progress.

| Flag | Description |
| --- | --- |
| `--output, -o` | Also write `run.json` and `run.md` into this directory. |
| `--rederive` | First replay each replicate's `stream.jsonl` into `trajectory.json` and `execution.json`. Use it after a decoder fix. Every row is rebuilt from the records with or without it. |

### `coder-eval migrate` — read an old run

```bash
coder-eval migrate runs/<run-id>            # writes runs/<run-id>-vnext
```

Older releases, such as coder-eval 0.12, wrote one `task.json` per replicate as its only
per-replicate record, beside the run-level files. `migrate` converts such a run directory into the current records: each `task.json` becomes an `execution.json`, a `trajectory.json`
and, when the old run graded it, a `grades.jsonl` line, and the run gets one `plan.json` and one `run.json`. A replicate
that cannot be read is kept as a quarantined row, and the command exits 1. A replicate whose
task holds a setting that the current task model cannot hold is quarantined too; the reason names the key when
`migrate` knows it. A 0.12 key that the current task model does not have is dropped when it holds its default value,
and a retired key that no current field holds, such as `working_directory_prefix`, is dropped
whatever its value.
A run that an earlier 0.20 build migrated can hold a grade for a replicate that the old run did not grade, and then
its pass rate can read 0.0: migrate the old run again, with `--out` and a new directory, because `migrate` refuses a
destination that is not empty.
A migrated dataset row keeps its row id and its suite id, so its suite gets a verdict. A script that
still reads the old `task.json` shape can use `coder_eval.pipeline.legacy.compat.task_json_view`,
which projects it from the new records (see [the report schema](REPORT_SCHEMA.md) for the two calls
that load the plugins first). A current run also writes this `task.json` beside the
records of each executed replicate, for evalboard and older readers. A migrated run can hold a credential if the old run
recorded one, so treat it as you treat the old run.

| Flag | Description |
| --- | --- |
| `--out` | Where to write the migrated run (default: `<OLD_RUN_DIR>-vnext` beside it). |

### `coder-eval export` and `coder-eval harbor`

`export` writes a task, or each task × variant of an experiment, as a Harbor task directory:

```bash
coder-eval export tasks/my_task.yaml -o dist/harbor/my_task
coder-eval export tasks/my_task.yaml -e experiments/model-comparison.yaml -o dist/harbor/my_experiment
```

Tasks with `llm_judge`, `agent_judge` or `uipath_eval` export as they are: provide model access
inside the verifier yourself. Trajectory criteria (`command_executed`, `commands_efficiency`,
`skill_triggered`) grade from `/logs/agent/trajectory.json`, which the agent phase writes. When
that file is missing, such a criterion fails with `status: error`, and a gating one
fails the row. The Harbor reward still reads `weighted_score`. The export refuses a task with a `cli_called`
criterion, and a task with a criterion type of a package that no `coder-eval` extra installs.
`coder-eval harbor reward` writes Harbor's reward file from a graded run.

The verifier grades the agent's directory in place, and installs each declared `env_packages`
tree that the agent phase lost. For example, a node task whose `post_run` deleted
`node_modules` gets `bun add` (or `npm install`) in the verifier. That install rewrites
`package.json` and the lockfile, needs the network, and counts against
`verifier.timeout_sec`. With `network: none` the install fails, `evaluate` exits 1, and the
trial is masked.

### Claude Code slash commands

Authoring and analysis commands ship in the [Claude Code plugin](PLUGIN.md), so they work in
**any** repository:

```
/plugin marketplace add UiPath/coder_eval
```

| Command | Description |
| --- | --- |
| `/coder-eval:task` | Create evaluation task YAML files from a natural language description. |
| `/coder-eval:analyze <path>` | Analyze evaluation runs and suggest improvements to tasks, config and prompts. |

The plugin has six skills. See [Claude Code Plugin](PLUGIN.md).

## API Routing & Benchmarking

`--backend` or the `API_BACKEND` variable selects the route of the agent's model calls for each
harness whose contract sets `honours_route`: Claude Code, Grok Build and Freehand (see the
`honours_route` column in [Run-Limit Parity](agents/HARNESS_PARITY.md#how-each-harness-reports)).
The judge and simulator routes are resolved from it, unless `EVALUATION_BACKEND` names their own
backend (see below). Other harnesses use their own provider settings.
The backends:

- **Direct API** (`--backend direct`, the default). Claude Code calls the Anthropic API directly
  with `ANTHROPIC_API_KEY`. Grok Build calls the endpoint in `GROK_BASE_URL` with `GROK_API_KEY`
  (see [Grok Build](agents/GROK_BUILD.md)). Freehand calls the Anthropic API with
  `ANTHROPIC_API_KEY`, or, with `provider: openai`, `https://api.openai.com/v1` or the endpoint in
  `FREEHAND_OPENAI_BASE_URL`, with `OPENAI_API_KEY` (see [Freehand](agents/FREEHAND.md)).
- **AWS Bedrock** (`--backend bedrock`) routes through AWS Bedrock with bearer-token auth. Set
  `AWS_BEARER_TOKEN_BEDROCK`, `AWS_REGION` and `BEDROCK_MODEL`.
- **LiteLLM** (`--backend litellm`) routes through a LiteLLM proxy. Set `LITELLM_BASE_URL`,
  `LITELLM_AUTH_TOKEN` and `LITELLM_MODEL`. Claude Code speaks Anthropic Messages to the proxy and
  Grok Build speaks Chat Completions. Freehand speaks Anthropic Messages, or, with
  `provider: openai`, the Responses API. `plan` refuses a `LITELLM_BASE_URL` that is not an http(s)
  URL with a host, or that has a malformed host or port (port 0 included). Grok Build saves the
  URL in its `config.toml`, so for Grok Build `plan` also refuses a `LITELLM_BASE_URL` that
  carries a user name, a password, a query or a fragment. Freehand gets the URL on its command
  line, so `plan` refuses such a URL for Freehand too. Claude Code accepts such a URL.

```bash
coder-eval run tasks/hello_date.yaml                    # direct (default)
coder-eval run tasks/hello_date.yaml --backend bedrock  # via Bedrock
```

The judges and the dialog simulator resolve their own route. On the LiteLLM backend with
`EVALUATION_BACKEND` unset, they use Bedrock when its credentials are set, else the direct API.
`EVALUATION_BACKEND` (`bedrock` or `direct`) sends the judges and the simulator to that backend,
apart from the agent's: with `--backend direct` and `EVALUATION_BACKEND=bedrock`, the agent calls
its own provider while the evaluation calls go to Bedrock. `EVALUATION_BACKEND=bedrock` needs the
Bedrock settings of `--backend bedrock`. `checker_context.api_route` can select the judge's backend,
and it wins over `EVALUATION_BACKEND` (see
[Checker Context](TASK_DEFINITION_GUIDE.md#checker-context)).

> **For official benchmarking, use the direct API (`--backend direct`).**

## Output Structure

```
runs/
├── <run-id>/                          # one run directory, YYYY-MM-DD_HH-MM-SS
│   ├── plan.json                      # the resolved plan, frozen
│   ├── rows.jsonl                     # one row summary per line, appended
│   ├── run.json                       # the index: typed rows and tallies
│   ├── run.md / run.html              # the run reports
│   ├── experiment.json                # the 0.12.7 roll-up, for evalboard and older readers
│   ├── <variant_id>/                  # "default" without an experiment
│   │   ├── variant.md / variant.html  # the run report over this variant's rows
│   │   ├── variant.json               # the 0.12.7 roll-up of this variant
│   │   ├── <suite_id>/suite.json      # the 0.12.7 roll-up of a dataset-backed suite
│   │   └── <task_id>/                 # a dataset row adds /<row_id>
│   │       └── 00/                    # replicate index, one directory per replicate
│   │           ├── stream.jsonl       # raw harness lines and runner events
│   │           ├── trajectory.json    # ATIF trajectory
│   │           ├── execution.json     # how the agent phase ended
│   │           ├── grades.jsonl       # one grade per line, the last is current
│   │           ├── task.json          # the replicate in the old one-file shape, for evalboard and older readers
│   │           ├── task.log / grade.log
│   │           ├── task.html
│   │           ├── judge/             # judge transcripts
│   │           └── artifacts/         # the preserved workspace; a graded row drops dependency and cache trees (not with --preservation-mode NONE)
│   └── ...
└── latest -> <run-id>/                # symlink to the most recent run
```

The status of a replicate is not stored. It is derived from `execution.json` and the last
line of `grades.jsonl`, and `run.json` carries it on each row. The
[record format](RECORD_FORMAT.md) has the fields of every file.

### Replicates

Run the same (task, variant) N times with `repeats:` in an experiment YAML, or with
`--repeats N` on the CLI. Each replicate has its own `NN/` directory. `run.json` has one
tally per task across its replicates. With two or more variants, it also has the experiment
statistics: per task, the best variant, a tie flag, the spread and every replicate's score.
With exactly two variants that each scored at least two tasks, it has a Welch t-test
p-value, unless a variant's rows include ungraded ones and none is measured. The default is 1 (no repetition).

## Suite Thresholds & Classification Metrics

Any criterion on a **dataset-backed** task (see [Bring Your Own Dataset](DATASETS.md)) can
gate the whole suite, not only single rows. Each criterion's aggregate has
`count / mean / median / std / min / max` when a row measured a score, and `completion_rate`: the
rows whose criterion produced its own result, over all rows (a row whose criterion could not run is
not completed). The classification criteria
(`classification_match`, `skill_triggered`) also give the accuracy, the per-label precision,
recall and F1, and a confusion matrix. Add `suite_thresholds` to require a minimum for any of
those metrics. The run exits non-zero if a gate fails:

```yaml
success_criteria:
  - type: skill_triggered
    description: "uipath-agents activation"
    skill_name: uipath-agents
    expected_skill: "${row.expected_skill}"   # "" for rows where it must not fire
    suite_thresholds:
      recall.yes: 0.70      # fired on ≥70% of rows that needed it
      precision.yes: 0.80   # ≤20% false activations
```

The metric keys are `accuracy`, `macro_f1`, `weighted_f1`, `micro_f1`, and per label
`precision.<label>`, `recall.<label>` and `f1.<label>`. The verdict is in `run.json`, on the
tally of each (variant, suite) pair. See also
[A/B Experiments](AB_EXPERIMENTS.md#measuring-the-difference).

## Environment Variables

Set these in `.env` (copy it from `.env.example`). A value in `.env` wins over the shell.

| Variable | Required | Description |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | For Claude Code, Freehand and the direct judge | Anthropic API key. |
| `CLAUDE_CODE_OAUTH_TOKEN` | No | A Claude Code login token. When it and `ANTHROPIC_API_KEY` are both set, the agent uses this token; see [Claude Code](agents/CLAUDE_CODE.md). |
| `API_BACKEND` | No | `direct`, `bedrock` or `litellm` (default: `direct`): the route of the model calls of each harness whose contract sets `honours_route` (Claude Code, Grok Build and Freehand); the judge and simulator routes are resolved from it unless `EVALUATION_BACKEND` is set. `--backend` overrides it. |
| `EVALUATION_BACKEND` | No | `bedrock` or `direct` (default: unset): the backend of the judges and the dialog simulator, apart from the agent's; `bedrock` needs the Bedrock settings, `BEDROCK_MODEL` included. Unset, they follow `API_BACKEND`. |
| `AWS_BEARER_TOKEN_BEDROCK` | For Bedrock | AWS Bedrock bearer token. |
| `AWS_REGION` | For Bedrock | AWS region of the Bedrock endpoint (e.g. `eu-north-1`). |
| `BEDROCK_MODEL` | No | Cross-region Bedrock model ID. |
| `BEDROCK_SMALL_MODEL` | No | Cross-region Bedrock small model ID. |
| `LITELLM_BASE_URL` / `LITELLM_AUTH_TOKEN` | For LiteLLM | The proxy URL and its token. |
| `LITELLM_MODEL` / `LITELLM_SMALL_MODEL` | For LiteLLM | The models to request from the proxy. |
| `LITELLM_COST_LOG` | No | The file the proxy writes its cost log to. Unset means static pricing. |
| `IS_SANDBOX` | On a root host | `1` states that the host is a disposable sandbox, so Claude Code may run `bypassPermissions` as root. See [Claude Code](agents/CLAUDE_CODE.md#setup). |
| `CLAUDE_CODE_BUBBLEWRAP` | No | `1`, `true`, `yes` or `on` states that the turn runs in a bubblewrap sandbox, which Claude Code also accepts for `bypassPermissions` as root. See [Claude Code](agents/CLAUDE_CODE.md#setup). |
| `CODEX_API_KEY` / `CODEX_BASE_URL` / `CODEX_MODEL` / `CODEX_API_VERSION` | For Codex | Codex auth and endpoint routing. See the [Codex agent guide](agents/CODEX.md). |
| `GEMINI_API_KEY` / `ANTIGRAVITY_MODEL` | For Antigravity | Antigravity auth and model. See the [Antigravity agent guide](agents/ANTIGRAVITY.md). |
| `GROK_API_KEY` / `GROK_BASE_URL` | For Grok Build | The key and the OpenAI-compatible endpoint of the direct route (default: `https://api.x.ai/v1`). The Bedrock route uses `AWS_BEARER_TOKEN_BEDROCK`, and the LiteLLM route uses `LITELLM_AUTH_TOKEN`. See the [Grok Build agent guide](agents/GROK_BUILD.md). |
| `OPENAI_API_KEY` | For Freehand with `provider: openai` | The OpenAI key of the direct route. The Bedrock route does not take the OpenAI provider, and the LiteLLM route uses `LITELLM_AUTH_TOKEN`. See the [Freehand agent guide](agents/FREEHAND.md). |
| `FREEHAND_OPENAI_BASE_URL` | For Freehand with `provider: openai` on another endpoint | The OpenAI-compatible endpoint of the direct route, for example an Azure OpenAI v1 endpoint `https://<resource>.openai.azure.com/openai/v1`; the key stays in `OPENAI_API_KEY`. Unset: `https://api.openai.com/v1`. See the [Freehand agent guide](agents/FREEHAND.md). |
| `RUNS_DIR` | No | Parent directory of new run directories (default: `runs`). |
| `LOG_LEVEL` | No | Logging level (default: `INFO`), in any case: `info` is accepted. `DEBUG` shows every library, as `-vv` does. An unknown name stops the command with exit 2. |
| `LOG_TO_FILE` | No | Enable file logging (default: `false`). |
| `TELEMETRY_ENABLED` | No | Anonymous usage telemetry, **on by default**. Set `false` to disable it. See [Usage Telemetry](#usage-telemetry). |
| `TELEMETRY_CONNECTION_STRING` | No | Send the telemetry to your own Application Insights resource (aliases: `APPLICATIONINSIGHTS_CONNECTION_STRING`, `UIPATH_AI_CONNECTION_STRING`). |
| `TELEMETRY_SOURCE` | No | The `Source` dimension (default: `coder-eval`). |

A `$VAR` or `${VAR}` in a plugin `path` expands from the environment. A variable that is not
set makes `plan` fail. The 0.12.7 variables `DEFAULT_AGENT_MODEL`, `DEFAULT_PERMISSION_MODE` and
`DEFAULT_MAX_TURNS` stop the command with a message that names their replacement:
to change a default, pass your own experiment with `-e` or override a value with `-D`.

### Usage Telemetry

`coder-eval` collects **anonymous usage telemetry**: one event when a run starts, one when each
task ends, and one per command, with the command name, the outcome, the counts, the durations,
the model and agent names, an anonymous install id and platform information. It **never**
captures a prompt, a file content or a path, and it sends a task or variant id only as a one-way
hash. Telemetry is **on by default**, and the first run prints a one-time notice to stderr.

- **To disable it:** set `TELEMETRY_ENABLED=false` in `.env` or in the environment.
- **To send it to your own resource:** set `TELEMETRY_CONNECTION_STRING` to your Azure
  Application Insights connection string.

## Troubleshooting

| Problem | Solution |
| --- | --- |
| `plan` says a credential is missing | Create `.env` from `.env.example` and add your key. |
| `claude command not found` | Install the Claude Code CLI and put `claude` on `PATH`. |
| `uv command not found` | `brew install uv` or `pip install uv`. |
| Tests fail in a checkout | Run `make sync`, then `make verify`. |
