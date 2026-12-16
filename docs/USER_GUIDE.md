---
description: >-
  Complete Coder Eval reference — every CLI command and flag, configuration
  layers and -D overrides, environment variables, run outputs, and reports for
  evaluating AI coding agents.
---

# Coder Eval User Guide

The full command, configuration, and output reference. For a gentle introduction
start with the [tutorials](tutorials/README.md); for the task-file schema see the
[Task Definition Guide](TASK_DEFINITION_GUIDE.md).

## Table of Contents

- [CLI Commands](#cli-commands)
- [API Routing & Benchmarking](#api-routing--benchmarking)
- [Output Structure](#output-structure)
- [Suite Thresholds & Classification Metrics](#suite-thresholds--classification-metrics)
- [Environment Variables](#environment-variables)
- [Troubleshooting](#troubleshooting)

## CLI Commands

### `coder-eval run` — execute evaluations

```bash
coder-eval run                              # all tasks (discovers tasks/ recursively)
coder-eval run tasks/hello_date.yaml        # a single task
coder-eval run tasks/*.yaml --max-parallel 3  # multiple, 3 concurrent
coder-eval run tasks/hello_date.yaml --stream full  # live LLM output
```

| Flag | Description |
| --- | --- |
| `--max-parallel, -j` | Concurrent tasks (default: 1) |
| `--preservation-mode` | Sandbox persistence: `NONE` / `MOVE_ON_WRITE` / `DIRECT_WRITE`. Default is driver-derived (docker → `DIRECT_WRITE`, else `MOVE_ON_WRITE`); explicit value always wins. |
| `--run-dir` | Custom run directory (default: timestamped in `runs/`) |
| `-D path=value` / `--set` | Override any resolved task-config field (`agent`/`run_limits`/`sandbox` roots), e.g. `-D run_limits.max_turns=30 -D agent.permission_mode=plan -D agent.sdk_options.effort=high`. Repeatable; schema-validated. This is the way to set permission mode, turn/timeout limits, token/USD budget caps, tools, plugins, and SDK options. |
| `--model, -m` | Shorthand alias for `-D agent.model=…` (e.g., `claude-sonnet-5`) |
| `--driver` | Shorthand alias for `-D sandbox.driver=…` (`tempdir` or `docker`) |
| `--type, -T` | Override agent type for all tasks (`claude-code`, `codex`, `antigravity`, `opencode`, `pi`, `grok-build` (Grok Build), `delegate`, or a plugin kind). |
| `--repeats` | Run each `(task, variant)` N times (≥1); overrides experiment/variant `repeats:`. See [Replicates](#replicates). |
| `--resume` | Continue a run: reuse completed results, grade rows still owed a grade, and run unfinished tasks, folding results into `run.json`. Requires `--run-dir`. See [Resuming a run](#resuming-a-run). |
| `--allow-host-grading` | `--resume` only. Grade an executed-but-ungraded `driver: docker` row on this host instead of in a container of the task's own image (the default); the row is stamped `graded_on_host`. Rejected without `--resume`, since a fresh `run` grades inside the driver the task asks for. |
| `--sample N` | For dataset-backed tasks, run a fixed-seed random N-row sample (reproducible; cheap smoke test). See [Bring Your Own Dataset](DATASETS.md). |
| `--sample-per-stratum N` | For dataset-backed tasks, keep up to N rows per stratum (`stratify_field`). Overridden by `--sample`. Nondeterministic unless `dataset.sample_seed` is set — see [Bring Your Own Dataset](DATASETS.md). |
| `--include-skipped` | Also run tasks marked `skip: true` in their YAML (off by default so CI keeps excluding them). |
| `--exclude-tags` | Skip tasks matching any of these tags (comma-separated) |
| `--tags, -t` | Only run tasks matching any of these tags (comma-separated) |
| `--experiment, -e` | Experiment definition YAML for multi-variant comparison (default: `experiments/default.yaml`) |
| `--log-file` | Write logs to file |
| `--backend, -b` | API backend: `direct` or `bedrock` (default: from `API_BACKEND` env var) |
| `--stream, -s` | Stream LLM events to terminal: `full` or `minimal` (disables progress bar) |
| `--verbose, -v` | DEBUG-level logging |

**Run-time caps** — turns, wall-clock timeouts, and cumulative token / USD budgets — are not CLI
flags of their own. They live under `run_limits:` in the task YAML, or on the command line as
`-D run_limits.<field>=<value>` (e.g. `-D run_limits.max_usd=2.50`). The complete field reference is
in the [Task Definition Guide](TASK_DEFINITION_GUIDE.md#run-limits).

### `coder-eval execute` — run without grading

```bash
coder-eval execute tasks/hello_date.yaml                    # run, capture, score nothing
coder-eval execute tasks/*.yaml --run-dir ./my-run -j 3     # every `run` flag but two
```

Identical to `coder-eval run` except that no success criterion is checked. Each task
executes normally and its full trajectory lands in `task.json` as usual, but
`weighted_score` stays `null` and the row finalizes as `NOT_GRADED` — a reporting
category of its own, excluded from both sides of every pass rate. The two commands
share one implementation, so they cannot drift apart.

Use it when something *else* owns the verdict — an external harness that builds its own
container and runs its own tests — or to separate one expensive agent run from grading
you want to iterate on afterwards. Grade the results later with
[`coder-eval evaluate`](#coder-eval-evaluate--grade-without-running-an-agent).

**Only the verdict is withheld, never the facts of the run.** A crash, timeout, or
budget breach still reports `ERROR` / `TIMEOUT` / `TOKEN_BUDGET_EXCEEDED` and still
exits non-zero, exactly as under `run`.

Exhausting `max_turns` is the one fact that does *not* become a status here. Under
`run` it decides the outcome only when the criteria fail — a max-turns trajectory
whose criteria pass is `SUCCESS` — so it is not knowable without grading. `execute`
records `max_turns_exhausted: true` on the row and finalizes `NOT_GRADED`; the later
grade reads the flag and reaches exactly the status `run` would have. Rows like this
are picked up by `run --resume`, which owes a grade to anything executed but never
scored — including a row that also timed out or tripped a budget.

Every `run` flag is available except three things, each refused rather than quietly
degraded:

| Not supported | Why |
| --- | --- |
| `--junit-xml` | A JUnit report reports verdicts, and there are none. |
| `--allow-host-grading` | It decides how an executed-but-ungraded row is *graded*, and `execute` grades nothing. |
| Simulation tasks with an LLM-simulated user | The dialog loop reads criteria results to decide whether to keep talking, so an ungraded dialog would silently change its own stopping behavior. Rejected by name at startup. A [scripted dialog](DIALOG_MODE.md#scripted-dialogs) (`simulation.turns`) reads none and is accepted. |

`stop_early:` blocks are also inert here: early stop exists to cut a run once the
criteria decide the outcome, and under `execute` the full trajectory is the deliverable.

`--resume` **is** supported, and `run --resume` pairs with it (see below).

### Resuming a run

`--resume` continues an interrupted run without re-paying for finished work. It
requires `--run-dir` (an auto-generated directory is always fresh).

What it owes each task depends on what it finds in that task's `task.json`:

| On disk | `run --resume` | `execute --resume` |
| --- | --- | --- |
| No `task.json`, unreadable, or no `final_status` | re-run | re-run |
| `NOT_GRADED` | **grade in place** | already complete |
| `ERROR` with `error_phase: grading`, even with a score or partial criteria | **retry grading in place** | already complete |
| Any other executed row (`iteration_count > 0`) with no score or criteria vector | **grade in place** | already complete |
| All other finalized rows, including scored `FAILURE` and execution-phase `ERROR` | already complete | already complete |

**"Finished" is relative to the resuming command.** A `NOT_GRADED` row owes
`execute` nothing — it finished executing — but owes `run` a grade. A grading-phase
`ERROR` also owes a new grading attempt, even if the failed grader left a score
or partial criteria. For other rows, eligibility follows the row's **evidence**:
an `execute` row that also tripped a run
limit lands unscored with category `error`/`failed`, and it is owed a grade just
the same. But evidence of "no verdict" is not enough on its own — a container
that died before writing `task.json` also has none, and it never ran an agent
phase to grade, so a row must ALSO show `iteration_count > 0` (or say
`NOT_GRADED` outright) before `run --resume` will grade it. So
`run --resume` runs the criteria against the trajectory and workspace already on
disk instead of re-running the agent, which is the whole reason to split the two
commands:

```bash
coder-eval execute tasks/*.yaml --run-dir ./r    # expensive half
coder-eval run     tasks/*.yaml --run-dir ./r --resume   # grades what execute left
```

**Resume does not replay finished agent execution.** A grading-phase `ERROR`
retries grading only. Other rows with a verdict remain complete; delete a task's
`task.json` to force an agent re-run. A task about to
re-run has its stale `artifacts/<task_id>` cleared first, so leftover files from
a killed container cannot satisfy a file-based criterion.

A run-config mismatch is **warned, not refused**: resumed tasks keep their
original-config results, so the run genuinely mixes configs. The `grade` flag is
exempt from that warning, because `execute` → `run --resume` is a supported flow
rather than a config mistake.

**A dataset task must pin its sample to be resumable.** Stratified sampling
(`--sample-per-stratum` / `dataset.sample_per_stratum`) re-draws on every
invocation, and each row is its own task (`<task_id>/<row_id>`) with its own run
directory. A resume therefore draws a *different* row set, finds no `task.json`
for it, and pays for the agent a second time while the executed rows sit
orphaned in the run dir. Set `dataset.sample_seed`, or use `--sample N` (which is
seeded), before splitting a dataset run across `execute` and `run --resume`.

### `coder-eval plan` — validate tasks

```bash
coder-eval plan                # validate all tasks
coder-eval plan tasks/*.yaml   # validate specific tasks
```

Checks task syntax, required CLI tools, API keys, and schema validity without executing.

| Flag | Description |
| --- | --- |
| `--experiment, -e` | Experiment definition YAML to resolve variants against (default: `experiments/default.yaml`). |

### `coder-eval evaluate` — grade without running an agent

Two shapes, told apart by whether the target holds a `task.json`:

```bash
# 1. Grade a directory against a task
coder-eval evaluate tasks/hello_date.yaml ./my_solution

# 2. Re-grade a finished run — including one left NOT_GRADED by `execute`
coder-eval execute  tasks/hello_date.yaml --run-dir ./r
coder-eval evaluate ./r/default/hello_date/00   # grades the row and refreshes ./r/run.json
```

**Run-directory mode** rebuilds the task from the run's own recorded
`task_config.resolved`, not by re-reading the YAML. That is what makes the grade
describe the run that happened: variant overrides, `-D` flags and dataset row
expansion are already baked into `resolved`, so re-loading the source would
silently grade a *different* task. The run's trajectory is restored too, so
criteria that read the agent's tool calls (`command_executed`, `skill_triggered`,
judges with trajectory) score exactly as they would have during the run.

It writes the verdict back into the run's `task.json` and keeps the pre-grade
record beside it as `task.execute.json`. It then rebuilds the run's
`run.json` from the rows on disk, so `run.json` reports the verdict with no second command
and no second copy of the results. A row that is not inside a run directory gets no
`run.json`, a symlinked `run.json` is refused, and a failed refresh only warns — the exit
code is always the verdict's. If grading itself crashes, recovery keeps the
immediate prior record and appends the incident to `error_history`, preserving
the prior verdict. `run --resume` can retry an existing grading-phase `ERROR`
without replaying the agent.

**A run directory is untrusted input.** It is a shareable artifact — the whole
point of the detached flow is that one machine executes and another grades — and
rebuilding the task from it means the run dir decides what runs on your host,
with your environment. So the recorded config is refused rather than assumed:

- A recorded config that carries shell (`run_command` criteria, `agent_judge`,
  `uipath_eval`, an authored `post_run`, and on the `--copy` path `pre_run`) needs
  `--allow-recorded-commands`. The message names every command first. Passing the
  task file explicitly bypasses this — that config came from you.

  `post_run` is scanned on **both** paths, because it now runs on both — but a
  command your own `experiments/default.yaml` contributes to every task is
  exempt. The record did not choose it, running it is exactly what your own
  config does on every run, and prompting on it would fire for 100% of run
  directories — a refusal that always fires stops being read.
- A run made with `driver: docker` is graded **in a container of the task's own
  image**, so its criteria address the same paths and toolchain they did during
  the run. Starting that container is itself a capability the record chose — it
  names the image, and the default credential allowlist is forwarded into it —
  so it is listed by the same gate and needs the same `--allow-recorded-commands`
  (or an explicit task file). Grading this way needs a working docker daemon, and
  may pull or build an image.

  `--allow-host-grading` is the escape hatch: no docker here, or criteria you
  know are host-portable. It grades on this machine instead, and stamps the row
  `graded_on_host` so it is never silently compared with a container-graded one.

  Two limits are worth knowing before you rely on **container grading**. The
  grading container is a **second, fresh** container: only the workspace crosses
  from the one that ran the agent, and `pre_run` is **not** re-run — so a
  criterion that depends on state `pre_run` put outside the workspace (a symlink
  in `/root`, an installed package, a started service) will not see it. And for a
  `dockerfile_path` task the grading phase re-runs `docker build`, so a
  Dockerfile or base image that changed between the two phases yields a different
  grading image; nothing records the image identity, so that one cannot be
  detected after the fact.

  Both are warned about at dispatch **and** stamped onto the row, so a consumer
  can filter them out rather than take the console's word for it:
  `environment_info.graded_without_pre_run` carries the number of `pre_run`
  commands that did not re-run, and `environment_info.graded_with_rebuilt_image`
  names the Dockerfile that was rebuilt. For either, a single `coder-eval run` is
  exact.

`run --resume` is not affected by the gate at all: it re-resolves the task from
your own YAML rather than from the record.

Why it is not merely nicer: `tasks/byod_smoke_test.yaml` asserts
`test -f /opt/byod_marker`, a file baked into its image. The identical row scores
`SUCCESS 1.000` graded in a container and `FAILURE 0.000` graded on your host —
because the host is answering "is that marker on THIS machine", which nobody
asked. A container-graded row carries no `graded_on_host` stamp, exactly like a
row `coder-eval run` produced.

Grading in a container needs a task file to resolve the image from. When the run
records none, `evaluate` says so and points at the two ways forward — pass the
task file explicitly, or `--allow-host-grading`.

Passing a task file **over** a run directory re-grades it with different
criteria, reusing the trajectory and workspace of a run you already paid for:

```bash
coder-eval evaluate tasks/hello_date.edited.yaml ./r/default/hello_date/00
```

**In-place vs. copy.** The two-argument form copies your directory into a fresh
sandbox (criteria can mutate the target, and it is your own tree). Run-directory
mode grades **in place**, because copying filters build output — `node_modules`,
`dist`, `build`, `.venv`, `.git` are all on the default ignore list, so a
criterion like `test -f dist/bundle.js` would fail as a *copying artifact*
rather than as a verdict. Override either default with `--in-place` / `--copy`.
Grading in place can still need network and install time: if the workspace is
missing `.venv`/`node_modules` (the ignore list above stripped them, or the run
was captured across a container boundary) and the task declares
`sandbox.python`/`sandbox.node` `env_packages`, grading re-provisions them before
the criteria run, and can fail the grade outright if that install fails.

| Flag | Description |
| --- | --- |
| `--workspace` | Grade this directory instead of the run's own artifacts (run-directory mode only). |
| `--in-place / --copy` | Grade where the files are, or copy first. Default: in-place for a run directory, copy for a plain work directory. |
| `--preserve / --no-preserve` | Preserve sandbox after evaluation (default: preserve). Ignored when grading in place — an adopted directory is never moved or deleted. |
| `--run-dir` | Where the graded `task.json` lands (default: auto-generated timestamped dir in `runs/`). |
| `--allow-recorded-commands` | Accept a rebuilt config that would run shell (`run_command` criteria, judges, `pre_run`/`post_run`) or install packages on this host. Refused by default — a run directory is a shareable artifact, so its recorded config is untrusted input. |
| `--allow-host-grading` | Grade a `driver: docker` task on this host instead of in a container of the task's own image (the default). The row is stamped `graded_on_host` so it is never silently compared with a container-graded one. |
| `--verbose, -v` | DEBUG-level logging |

A re-grade refuses to run if the task's `reference:` directory changed since the
run (digest mismatch) — grading then would score the agent's old work against a
new answer key.

### `coder-eval report` — view results

```bash
coder-eval report runs/latest                 # view latest run (markdown to stdout)
coder-eval report runs/latest -o summary.md    # export markdown to a file
coder-eval report runs/latest --format html    # (re)render every task.json as task.html
coder-eval report runs/2026-06-22_14-32-27 --rebuild   # rebuild run.json + run.md in place
```

The `run` command already writes reports during execution; `report` re-displays or
re-exports them later. For the on-disk layout and field-level schema of the JSON it
reads, see [Output Structure](#output-structure) and the
[Report Schema](REPORT_SCHEMA.md).

| Flag | Description |
| --- | --- |
| `--output, -o` | Write to a file instead of stdout (markdown). |
| `--format, -f` | `md` (default), `html` or `junit`. `html` re-renders each `task.json` under the run dir to a `task.html` beside it (or to `-o` when exactly one task is found); `junit` writes JUnit XML from `run.json`. |
| `--rebuild` | Rebuild the run-level `run.json` + `run.md` in place from the finalized `task.json` files under the run dir. Cannot be combined with `--format` or `--output`. |

**Rebuilding `run.json`.** `--rebuild` re-derives the run-level `run.json` + `run.md`
from the finalized `task.json` files already on disk, using the same builder a live run
uses. Use it when a run dir's top-level summary is missing or stale — e.g. after
recovering an interrupted run or combining several run directories. Point it at the run
root (the directory that holds `run.json`); a task directory, or any directory inside a
run, is refused. It writes in place: to summarize a combined directory, gather the task
directories into it first, then rebuild that directory. Copy the task directories, not
whole run directories — a copied run keeps its own `run.json`, so its rows belong to it and
are left out. It rebuilds the **run-level summary only**; per-suite rollups
(`suite.json`/`suite.md`) and experiment reports (`experiment.json`/`experiment.md`) are
*not* rebuilt, because the per-row suite/variant grouping they need is not recoverable
from `task.json` alone. It exits 1 when no finalized `task.json` is found. A rebuild —
including the one `coder-eval evaluate <run_dir>` runs — records the rebuilding host's
coder-eval version and environment in `run.json`.

### Claude Code slash commands

Authoring and analysis commands ship in the [Claude Code plugin](PLUGIN.md), so they work
in **any** repository rather than only this one:

```
/plugin marketplace add UiPath/coder_eval
```

| Command | Description |
| --- | --- |
| `/coder-eval:task` | Create evaluation task YAML files from a natural language description. |
| `/coder-eval:analyze <path>` | Analyze evaluation runs and suggest improvements to tasks, config, and prompts. Works at task, variant, or run scope. |

See [Claude Code Plugin](PLUGIN.md) for the full set of six skills. The
`.claude/commands/` directory in this repository holds contributor-only tooling
(code review, planning) that is deliberately not shipped.

<a id="api-routing--benchmarking"></a>

## API Routing & Benchmarking

`coder-eval` supports two API routing modes, selected via `--backend` or the
`API_BACKEND` env var:

- **Direct API** (`--backend direct`, default) — calls the Anthropic API directly
  using your `ANTHROPIC_API_KEY`. Accurate token/cost reporting from the SDK.
- **AWS Bedrock** (`--backend bedrock`) — routes through AWS Bedrock with bearer
  token auth. Useful for cross-region model access and org-managed AWS deployments.

```bash
coder-eval run tasks/hello_date.yaml                    # direct (default)
coder-eval run tasks/hello_date.yaml --backend bedrock  # via Bedrock (set BEDROCK_* in .env)
```

> **For official benchmarking, use the direct API (`--backend direct`)** for accurate token/cost reporting.

## Output Structure

```
runs/
├── 2026-02-26_14-30-00/               # Timestamped run directory
│   ├── run.json                       # Run-level summary (tasks, durations, tokens)
│   ├── run.md                         # Run-level markdown report
│   ├── experiment.md / .json / .log   # Cross-variant comparison + aggregated log
│   ├── <variant_id>/                  # Per-variant directory
│   │   ├── variant.md / variant.json  # Variant aggregate report + data
│   │   └── <task_id>/
│   │       └── 00/                    # Replicate index — one dir per replicate
│   │           ├── task.json          # Evaluation result
│   │           ├── task.log           # Execution log
│   │           └── artifacts/         # Preserved sandbox (unless --preservation-mode NONE)
│   └── ...
└── latest -> 2026-02-26_14-30-00/     # Symlink to most recent run
```

### Replicates

Run the same (task, variant) N times via `repeats:` in an experiment YAML or
`--repeats N` on the CLI. Per-replicate results live in separate `NN/` directories;
reports aggregate them with bootstrap confidence intervals and (for 2-variant
experiments) a paired mean-difference test. Defaults to 1 (no repetition).

For a field-level reference to `run.json`, `variant.json`, `task.json`, and the
suite/experiment rollups, see the [Report Schema](REPORT_SCHEMA.md).

<a id="suite-thresholds--classification-metrics"></a>

## Suite Thresholds & Classification Metrics

Any criterion on a **dataset-backed** task (see [Bring Your Own Dataset](DATASETS.md))
can gate the whole suite, not just individual rows. Each criterion's `aggregate()`
emits `count / mean / median / std / min / max`, and classification-style criteria
(`classification_match`, `skill_triggered`) additionally emit accuracy, per-label
precision/recall/F1, and a confusion matrix. Add `suite_thresholds` to require a
minimum for any of those metrics — the run exits non-zero if any gate fails:

```yaml
success_criteria:
  - type: skill_triggered
    skill_name: uipath-agents
    expected_skill: "${row.expected_skill}"   # "" for rows where it shouldn't fire
    suite_thresholds:
      recall.yes: 0.70      # fired on ≥70% of rows that needed it
      precision.yes: 0.80   # ≤20% false activations
```

Available metric keys: `accuracy`, `macro_f1`, `weighted_f1`, `micro_f1`, and
per-label `precision.<label>` / `recall.<label>` / `f1.<label>`. This makes
Coder Eval usable as a SkillsBench-style activation harness. Full details and the
suite-rollup outputs live in [A/B Experiments](AB_EXPERIMENTS.md#measuring-the-difference)
and the [Task Definition Guide](TASK_DEFINITION_GUIDE.md).

## Environment Variables

Set these in `.env` (copy from `.env.example`).

| Variable | Required | Description |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | Yes (for Claude Code) | Anthropic API key |
| `API_BACKEND` | No | API backend: `direct` or `bedrock` (default: `direct`). Overridden by `--backend`. |
| `AWS_BEARER_TOKEN_BEDROCK` | For Bedrock | AWS Bedrock bearer token for authentication |
| `AWS_REGION` | For Bedrock | AWS region for Bedrock endpoint (e.g., `eu-north-1`) |
| `BEDROCK_MODEL` | No | Cross-region Bedrock model ID (e.g., `eu.anthropic.claude-sonnet-5`) |
| `BEDROCK_SMALL_MODEL` | No | Cross-region Bedrock small/fast model ID |
| `CODEX_API_KEY` / `CODEX_BASE_URL` / `CODEX_MODEL` / `CODEX_API_VERSION` | For Codex | Codex agent auth & endpoint routing — see [Codex Agent Guide](agents/CODEX.md#endpoint-routing). |
| `XAI_API_KEY` | For Grok Build | Grok Build key on xAI's own endpoint. A custom endpoint such as Azure Foundry names its key variable in `agent.api_key_env` — see [Grok Build Agent Guide](agents/GROK_BUILD.md#setup). |
| `GEMINI_API_KEY` / `ANTIGRAVITY_MODEL` | For Antigravity | Antigravity (Gemini) agent auth & model — see [Antigravity Agent Guide](agents/ANTIGRAVITY.md#setup). |
| `DELEGATE_ENV` / `DELEGATE_BACKEND_URL` / `DELEGATE_AUTH_TOKEN` / `DELEGATE_TENANT_ID` / `DELEGATE_ORG_ID` / `DELEGATE_ORG_SLUG` / `DELEGATE_TENANT_SLUG` | For Delegate | Delegate agent backend routing & auth — see [Delegate Agent Guide](agents/DELEGATE.md#setup). |
| `UIPATH_PLUGIN_MARKETPLACE_DIR` | No | Conventional base directory for local plugins. Not special-cased by the framework: **any** `$VAR` / `${VAR}` referenced in a plugin `path` is expanded from the environment, so a plugin path like `$UIPATH_PLUGIN_MARKETPLACE_DIR/my-plugin` resolves against this variable. (An undefined variable in a plugin path logs a warning.) |
| `PLUGIN_TOOLS_DIR` | No | A *separate* mechanism from the above: the canonical `node_modules/@uipath` directory used to pin UiPath CLI plugin discovery (not path substitution). When unset, the sandbox auto-derives it from the resolved `uip` binary. |
| `CODER_EVAL_REMEDIATE_HOME_PLUGINS` | No | **DESTRUCTIVE.** Truthy deletes `$HOME/node_modules/@uipath` at sandbox setup to clear sibling-task pollution on dedicated eval hosts. Off by default; do **not** enable on developer workstations. |
| `LOG_LEVEL` | No | Logging level (default: INFO) |
| `LOG_TO_FILE` | No | Enable file logging (default: false) |
| `TELEMETRY_ENABLED` | No | Anonymous usage telemetry, **on by default**. Set `false` to disable entirely — see [Usage Telemetry](#usage-telemetry). |
| `TELEMETRY_CONNECTION_STRING` | No | Route telemetry to your own App Insights resource instead of the shared default (aliases: `APPLICATIONINSIGHTS_CONNECTION_STRING`, `UIPATH_AI_CONNECTION_STRING`) |
| `TELEMETRY_SOURCE` | No | Origin stamp emitted as the `Source` dimension (default: `coder-eval`) |

### Usage Telemetry

`coder-eval` collects **anonymous usage telemetry** (command names, outcomes, counts,
durations, an anonymous per-install id, and platform info) to help improve the tool.
It **never** captures prompts, file contents, or repo paths. Telemetry is **on by
default** and the first run prints a one-time notice to stderr disclosing this.

- **Disable it entirely:** set `TELEMETRY_ENABLED=false` (in `.env` or the environment).
- **Send it to your own resource:** set `TELEMETRY_CONNECTION_STRING` to your Azure
  Application Insights connection string.

## Troubleshooting

| Problem | Solution |
| --- | --- |
| `ANTHROPIC_API_KEY is required` | Create `.env` from `.env.example` and add your key |
| `claude command not found` | `brew install claude` |
| `uv command not found` | `brew install uv` or `pip install uv` |
| Tests failing | `source .venv/bin/activate && uv pip install -e ".[dev]"` |
| Pre-commit hooks failing | `pre-commit autoupdate && pre-commit run --all-files` |
