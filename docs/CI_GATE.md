---
description: >-
  Run Coder Eval as a CI gate: the coder_eval GitHub Action, its inputs and
  outputs, and the JUnit XML report for test-report ingestion.
---

# CI Gate: GitHub Action and JUnit reports

<a id="ci-gate-github-action--junit-reports"></a>

Coder Eval ships a **CI gate**: a composite GitHub Action, listed on the Actions Marketplace as
[**coder_eval**](https://github.com/marketplace/actions/coder_eval). It installs the CLI, runs
your tasks, writes a JUnit XML report, and fails the build when a task fails. This page is the
reference for the Action and the JUnit output. For a walkthrough, see
[Tutorial 02: Running Coder Eval in CI](tutorials/02-ci-pipeline.md).

## The GitHub Action

The action is `action.yml` at the repository root. Reference it by repository path. There is no
Marketplace install step.

```yaml
- uses: actions/setup-node@v4      # the claude-code agent needs the Claude CLI
  with: { node-version: '22' }
- run: npm install -g @anthropic-ai/claude-code

- uses: UiPath/coder_eval@v0       # pin @vX.Y.Z for an exact release
  with:
    args: |
      tests/tasks/**/*.yaml
      --model
      claude-haiku-5-5
    env: |
      ANTHROPIC_API_KEY=${{ secrets.ANTHROPIC_API_KEY }}
```

The action is **agent-agnostic**. It installs `coder-eval`, but it does not install a
coding-agent runtime. Tasks on the default `claude-code` agent need the `claude` CLI on `PATH`
(Node and `@anthropic-ai/claude-code`). Your job must supply it before the action runs. For
another agent, add its extra (`extras`, below) and install its CLI if it has one.

### Inputs

There are eight inputs, and **none of them is a `coder-eval run` flag**. GitHub ignores an input
that the referenced tag does not define, and it gives no error. Thus a mistyped input, or one
that is newer than your pin, gives a run that measured something else and still exits 0. A
wrong CLI flag is a hard error. Therefore every flag goes through `args`, and an input exists
only where the action uses the value for more than passing it on.

| Input | Default | Purpose |
| --- | --- | --- |
| `args` | none | Everything for `coder-eval run`: task paths, globs and every flag, one argument per line, appended as written. See below. |
| `version` | the pinned release | The `coder-eval` version to install from PyPI, or `local` to install from the action checkout. |
| `extras` | none | Comma-separated `coder-eval` extras (`litellm`, `uipath,harbor`), put into the install requirement. |
| `extra-packages` | none | More requirements installed into the `coder-eval` tool environment (`uv tool install --with`), one per line. |
| `install-flags` | none | Flags for `uv tool install`, one per line (`--prerelease=allow`, `--extra-index-url …`). |
| `env` | none | Credentials and backend settings (see below). |
| `working-directory` | `.` | The directory in which every step of the action runs. See below. |
| `run-dir` | `runs/ci` | The run directory (`--run-dir`). The reports are written inside it. |

#### Writing `args`

**One argument per line, appended as written.** The action does no word splitting and no
pathname expansion. A flag and its value are **two lines**, or one line in `=` form:

```yaml
args: |
  tests/tasks/**/*.yaml
  --tags
  smoke
  --model=claude-haiku-5-5
  -D
  sandbox.docker.env_passthrough_extra=[AUTH_TOKEN,BASE_URL]
```

A flag and a value on one line arrive as one malformed token, and the CLI rejects it. The action
ignores blank lines, `#` comments and the whitespace around each line.

The action does not expand anything on purpose. A bracketed `-D` value is a bash character
class. An input that split on whitespace would keep it only until a file in the working
directory matched it, and then it would change the list without a warning.

<a id="writing-the-tasks-glob"></a>

The action passes task globs to the CLI **unexpanded**, and the CLI expands them:

- **`**` works.** `tests/tasks/**/*.yaml` is recursive. You do not need `globstar`.
- **A glob that matches nothing exits 1** with `No task files found!`.
- **Without `args`, the action does not run your suite.** With no task path, the CLI finds the
  tasks under `tasks/` in the working directory. Pass your paths.

#### Extras and plugins (`extras`, `extra-packages`, `install-flags`)

The action installs the CLI with `uv tool install`. That builds an isolated environment, and
its shims **shadow** every other `coder-eval` on `PATH`. A copy that you install beside it is
therefore never used. These inputs exist for that reason.

The base install holds the agentless `none` kind and Claude Code. `extras` adds a harness
(`codex`, `antigravity`, `opencode`, `pi`, `grok-build`, `freehand`, or `all`) or an optional feature to the same
environment:

```yaml
extras: codex          # -> coder-eval[codex]==<version>
```

`extra-packages` adds requirements *into* that environment, one per line: a PEP 508 specifier
or a local path. This is how a `coder-eval` plugin from outside this repository becomes
discoverable. An entry point is found only when the plugin is in the same virtualenv as its
host (see [Extending Coder Eval](EXTENDING.md)).

```yaml
extra-packages: |
  ./vendor/my-coder-eval-plugin
  some-published-plugin>=1.2
```

`install-flags` passes resolver flags through, one per line:

```yaml
install-flags: |
  --prerelease=allow
  --extra-index-url
  https://my-private-index.example/simple
```

#### Running from a subdirectory (`working-directory`)

A suite under `tests/` needs the run to happen there. GitHub rejects `working-directory:` on a
`uses:` step, and a job-level `defaults.run` does not reach into a composite action. Use this
input instead. It applies to **every** step of the action, so `run-dir`, the task paths in
`args` and each relative `extra-packages` entry resolve against it. The `run-dir` output is
reported as you gave it. A relative one is relative to this directory, not to the job's default
directory.

### Outputs

| Output | Description |
| --- | --- |
| `run-dir` | The run directory, as given. It holds `run.json` and `run.md`. |
| `junit-path` | The JUnit XML report, at `<run-dir>/junit.xml`. |
| `run-md-path` | The markdown run report, at `<run-dir>/run.md`. |

There is no `junit-path` **input**: the report belongs with the run that it describes. The
action does not append the report to `$GITHUB_STEP_SUMMARY`. A consumer that must redact the
report first cannot undo a write that already happened. Make that write yourself:

```yaml
- id: eval
  uses: UiPath/coder_eval@v0
  with: { args: "tests/tasks/**/*.yaml" }
- if: always()
  run: cat "${{ steps.eval.outputs.run-md-path }}" >> "$GITHUB_STEP_SUMMARY"
```

<a id="the-score-floor-minimum-task-score"></a>

### Exit code

The action exits with the exit code of `coder-eval run` (`coder-eval evaluate` follows the same rule
over the replicates it graded):

- `0`: every row passed, and every suite gate passed.
- `1`: a row failed, errored (on the agent or on infrastructure), a suite gate failed or was not
  evaluated (no row was measured, or the graded rows of the suite ran different criteria and one of
  them declares a suite threshold), a row was not graded, or the plan refused a task file (an error
  row) or the whole run. Under
  `coder-eval execute`, which grades nothing, no suite gate and no ungraded row is a reason. Under
  `coder-eval evaluate`, a grade that did not finish or was refused, or no replicate graded at all, is a
  reason. No suite gate is (a gate over a few replicates means nothing). A row that stays ungraded after its
  grade finished is a reason; a key whose grade did not finish counts once, as that grade.
- `2`: the run was interrupted, or the command refused to start: a setting in `env` is bad (for
  example an unknown `LOG_LEVEL`), or the CLI refused an option or an argument in `args`. stderr
  names the setting or the option.

When a run exits `1`, its last stderr line says why, for example
`exit 1: 3 row(s) infra_error, 1 suite gate(s) not evaluated`.

The action has no `minimum-task-score` input. By default, a row passes only when every gating
criterion reaches its own `pass_threshold`, so set the score floor on the criteria. To gate the whole
suite on a metric, use `suite_thresholds` (see
[Suite Thresholds](USER_GUIDE.md#suite-thresholds--classification-metrics)).

### Credentials via `env`

**`env` is the only channel for credentials and backend settings.** It takes `NAME=VALUE` pairs,
one per line. The action gives them to the `coder-eval` process **only**. It never writes them
to `$GITHUB_ENV` and never exports them into its own shell, so a secret cannot reach a later
step. Names must match `^[A-Za-z_][A-Za-z0-9_]*$`. The action refuses `PATH` and the loader and
shell-startup names (`LD_PRELOAD`, `BASH_ENV` and others). To add a tool directory, use
`$GITHUB_PATH` in an earlier step. The action ignores blank lines and `#` comments. Always take
values from repository secrets. Never write a secret as a literal.

```yaml
- uses: UiPath/coder_eval@v0
  with:
    args: tests/tasks/**/*.yaml
    env: |
      ANTHROPIC_API_KEY=${{ secrets.ANTHROPIC_API_KEY }}
      API_BACKEND=direct
```

Set what the run needs: `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`, `API_BACKEND`, the
Bedrock variables, `CODEX_API_KEY` for Codex, `GEMINI_API_KEY` for Antigravity,
`OPENROUTER_API_KEY` for Pi and OpenCode on OpenRouter, `GROK_API_KEY` and `GROK_BASE_URL` for
Grok Build, `OPENAI_API_KEY` for Freehand with `provider: openai` and `FREEHAND_OPENAI_BASE_URL`
for another endpoint, and the paths that your tasks expand.
The agent guides say what each harness needs: [Claude Code](agents/CLAUDE_CODE.md),
[Codex](agents/CODEX.md), [Antigravity](agents/ANTIGRAVITY.md),
[OpenCode](agents/OPENCODE.md), [Pi](agents/PI.md), [Grok Build](agents/GROK_BUILD.md) and
[Freehand](agents/FREEHAND.md).

### Security

Evaluated tasks run agent-generated code. **Do not** run this action under
`pull_request_target` with secrets that an untrusted fork PR can reach. For untrusted tasks,
use the [docker driver](DOCKER_ISOLATION.md). The `tempdir` driver is not a security boundary.

## JUnit XML output

Any run can write a JUnit XML report. CI platforms read this format for per-test annotations,
history and flake tracking. There are two entry points, and both use one renderer:

```bash
# During a run
coder-eval run tasks/*.yaml --junit-xml coder-eval-junit.xml

# After the run, from a finished run directory
coder-eval report runs/latest -f junit               # writes runs/latest/junit.xml
coder-eval report runs/latest -f junit -o out.xml    # writes to your path
```

The report is built **from the records on disk**: the index for the rows, the suite verdicts and
the tallies, `plan.json` for the skipped tasks, and each row's last grade in `grades.jsonl` for
the failure detail. `report` composes the index from `rows.jsonl` and does not write `run.json`.
See [the record format](RECORD_FORMAT.md) for the fields.

The mapping:

- **One `testsuite` per variant**, and one `testcase` per replicate, named
  `<task_id>[<replicate>]`. Each case carries the properties `model_used`, `weighted_score`,
  `total_cost_usd`, `total_tokens` and `visible_turns` when they are known.
- **The status category decides the case.** A `succeeded` row is a pass. A `failed` row is a
  `<failure>`, and an `error` row is an `<error>`. An `infra_error` row is an `<error>` too, and its
  message starts with `infra (<boundary>): `. The body lists the criteria of the last grade,
  capped at 10,000 characters. A case with no criteria to list holds the status and the row's error
  text. An `ungraded` row (from `coder-eval execute`, a dialog that ended before the agent's first
  turn, or a grade that could not be made) is `<skipped>`.
- **A `skipped` suite** holds one case per task that the plan skipped, with the reason.
- **A `suite-gates` suite** holds one case per gated suite (a suite with a `suite_thresholds`
  check). A case fails when the gate failed (`suite gate FAILED`) or was not evaluated: `suite gate
  not evaluated (0 measured rows)` when no row was measured, or `suite gate not evaluated
  (<reason>)` when the graded rows of the suite ran different criteria. The body names each metric
  that missed. A suite with no threshold has no case.

### Ingesting the report

**GitHub Actions**, with [`mikepenz/action-junit-report`](https://github.com/mikepenz/action-junit-report):

```yaml
- uses: mikepenz/action-junit-report@v5
  if: always()
  with:
    report_paths: coder-eval-junit.xml
```

**Azure DevOps**, with `PublishTestResults@2`:

```yaml
- task: PublishTestResults@2
  inputs:
    testResultsFormat: 'JUnit'
    testResultsFiles: 'coder-eval-junit.xml'
```

## See also

- [Tutorial 02: Running Coder Eval in CI](tutorials/02-ci-pipeline.md): the walkthrough.
- [Record format](RECORD_FORMAT.md): the records that the JUnit report reads.
- [User Guide](USER_GUIDE.md): the `run` and `report` commands.
- [Claude Code plugin](PLUGIN.md): its `ci` skill writes a workflow that uses this action.
