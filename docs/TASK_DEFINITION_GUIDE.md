---
description: >-
  How to write a Coder Eval task YAML — agent config, sandboxes, run limits,
  dataset fan-out, and the success criteria, with worked examples.
---

# Task Definition Guide

This guide tells how to write an evaluation task, with examples. It does not list the fields.
The fields, with their types and defaults, are generated from the models:

- [Task and experiment reference](TASK_REFERENCE.md): the task file, the sandbox, the run
  limits, the dataset, the simulation, and the experiment file.
- [Success criteria reference](CRITERIA.md): every [criterion](GLOSSARY.md#criterion) type and its fields.

`coder-eval plan <task.yaml>` gives the authoritative error for a task that does not
validate.

## Table of Contents

- [Task YAML Structure](#task-yaml-structure)
  - [dataset](#dataset)
  - [skip](#skip)
- [Tags](#tags)
- [Agent Configuration](#agent-configuration)
- [Run Limits](#run-limits)
- [Sandbox Configuration](#sandbox-configuration)
  - [Recording CLI Invocations](#recording-cli-invocations)
- [Template Sources](#template-sources)
- [Success Criteria](#success-criteria)
  - [Continuous Scoring](#continuous-scoring)
  - [Glob patterns in path](#glob-patterns-in-path)
  - [file_exists](#file_exists)
  - [file_contains](#file_contains)
  - [file_check](#file_check)
  - [json_check](#json_check)
  - [run_command](#run_command)
  - [file_matches_regex](#file_matches_regex)
  - [reference_comparison](#reference_comparison)
  - [command_executed](#command_executed)
  - [cli_called](#cli_called)
  - [commands_efficiency](#commands_efficiency)
  - [uipath_eval](#uipath_eval)
  - [llm_judge](#llm_judge)
  - [agent_judge](#agent_judge)
  - [classification_match](#classification_match)
  - [skill_triggered](#skill_triggered)
- [Checker Context](#checker-context)
- [Reference Solutions](#reference-solutions)
- [Pre-Run Commands](#pre-run-commands)
- [Post-Run Commands](#post-run-commands)
- [Simulation (Multi-Turn User Dialog)](#simulation-multi-turn-user-dialog)
- [Command Telemetry](#command-telemetry)
- [Complete Example](#complete-example)

## Task YAML Structure

Every task is a YAML file with this top-level structure:

<!-- lint-skip: doc-yaml -->
```yaml
task_id: "my_task"                    # Unique identifier (required)
description: "What this task tests"   # Human-readable description (required)
initial_prompt: "Instructions..."     # Prompt sent to the agent
tags: [smoke, golden, pure-python]    # Optional tags for filtering (kebab-case)

skip: false                           # Optional: quarantine this task (see below)

agent: { ... }                        # Agent configuration (optional, resolved from experiment)
sandbox: { ... }                      # Sandbox configuration (optional, defaults to tempdir)
run_limits: { ... }                   # Optional run-time caps (turns, wall-clock, tokens, USD)
success_criteria: [ ... ]             # List of criteria (required, at least 1)

reference: { ... }                    # Optional reference solution (a directory; never readable by the agent)
pre_run: [ ... ]                      # Optional commands before the agent starts
post_run: [ ... ]                     # Optional commands after the agent ends
dataset: { ... }                      # Optional dataset fan-out (one task -> N row-tasks)
simulation: { ... }                   # Optional multi-turn dialog with a simulated user
checker_context: { ... }              # Optional: backend/model for the judge side (llm_judge/agent_judge)
```

The task file forbids unknown fields, so a misspelled key fails at load. Each field is in the
[`TaskDefinition` reference](TASK_REFERENCE.md#taskdefinition). A task gives its prompt as
inline `initial_prompt` text. A `type: none` task gives none, and a dialog task can omit it. An
experiment layer can supply the prompt, the simulation or `type: none`: the rule is checked on
the resolved task, after the five layers.

### `dataset`

An optional `dataset:` block fans the task out into **one sub-task per row**. Each row-task gets
its own sandbox and its own [replicate](GLOSSARY.md#replicate) directory, and its `task_id` becomes `<task_id>/<row_id>`.
Row values go into `initial_prompt` and into the string leaves of `success_criteria` through
`${row.<field>}`. The expansion happens **before** the experiment [variants](GLOSSARY.md#variant) are resolved, so a
variant cannot override the dataset.

```yaml
dataset:
  rows:                                # inline rows — mutually exclusive with `paths`
    - id: alpha
      expected: "alpha"
  # paths: ["datasets/rows.jsonl"]     # or JSONL files, relative to this task YAML
  id_field: "id"                       # which row field is the row identifier
  sample_per_stratum: 5                # optional: keep up to N rows per stratum
  stratify_field: "expected_skill"     # which row field defines the stratum
  sample_seed: 1234                    # optional: pin the stratified draw
```

A grade command reads its row through `${row.<id_field>}`, for example
`command: "python3 $REFERENCE_DIR/check.py ${row.id}"`, not through its working directory, which
is the workspace root.

The fields are in the [`Dataset` reference](TASK_REFERENCE.md#dataset). The full guide, with the
row sources, the substitution rules, the sampling order, the suite scoring and worked
examples, is **[Bring Your Own Dataset](DATASETS.md)**.

### `skip`

`skip: true` quarantines a task. The plan records it as skipped, and it **never runs**: no
dataset fan-out, no variant resolution, no sandbox, no API call. Use it to park a task that is
blocked by something outside your control (an upstream bug, a missing service), without a
deletion of the YAML and its history.

The task file must still load. A task whose criterion type or agent kind comes from a package that
is not installed is refused when it loads, also with `skip: true`.

<!-- lint-skip: doc-yaml -->
```yaml
task_id: "flaky_upstream_service"
# Blocked: the mocked service times out under CI load (issue #123). Re-enable
# once the mock is fixed.
skip: true
```

Add a comment that names the blocker (a ticket link, an upstream issue), so the next reader
knows what must change before the task can come back. Run quarantined tasks on demand with
`coder-eval run --include-skipped`. CI does not set the flag, so they stay excluded there.

## Tags

The `tags` list puts tasks into groups for selective execution. Each tag is lowercase
kebab-case. A tag can have a namespace, as `key:value`, where both sides are kebab-case.

```yaml
tags: [smoke, golden, uipath-python, lifecycle:generate, connector:google-tasks]
```

A namespaced tag lets a downstream tool slice on one dimension (e.g. filter on `connector:*`).
Plain tags work with the `--tags` filters.

The tags that the shipped tasks use:

- `smoke`: a quick sanity check that must always pass. `smoke-pass` and `smoke-fail` split it
  into tasks that must succeed and failure-detection sentinels that must fail.
- `golden`: high-confidence reference tasks for framework validation.
- `basic`: simple tasks that test core functions.
- `example`: demonstration or tutorial tasks, not for CI.
- `pure-python`: no external SDK dependencies.
- `template`: uses template sources.
- `docker`: runs under `driver: docker`.

CLI filtering:

```bash
coder-eval run tasks/*.yaml --tags smoke-pass     # Smoke tasks expected to succeed
coder-eval run tasks/*.yaml --tags smoke-fail     # Smoke tasks expected to fail (failure-detection sentinels)
coder-eval run tasks/*.yaml --tags smoke          # Umbrella tag: all smoke tasks
coder-eval run tasks/*.yaml --tags golden,basic   # Run golden OR basic tasks
coder-eval run tasks/*.yaml --exclude-tags example # Skip example tasks
```

## Agent Configuration

Run-time caps (turns, wall-clock, tokens, USD) are **not** part of this block. They are under
[`run_limits`](#run-limits).

```yaml
agent:
  type: "claude-code"                 # Agent type — optional if supplied via experiment / --type
  permission_mode: "acceptEdits"      # Permission mode (see below)
  allowed_tools:                      # The tools offered, and run without a prompt
    - "Read"
    - "Write"
    - "Bash"
  model: "claude-sonnet-5"            # Optional: specific model
  sdk_options:                        # Optional: Claude Code SDK pass-through
    effort: high                      # any non-framework-managed ClaudeAgentOptions field
```

The fields that every [harness](GLOSSARY.md#harness) accepts are in the
[`BaseAgentConfig` reference](TASK_REFERENCE.md#baseagentconfig). A harness kind adds its own
fields, which its agent guide lists. For Claude Code, these are `sdk_options`,
`system_prompt_mode`, `claude_settings` and `setting_sources` (see the
[Claude Code agent guide](agents/CLAUDE_CODE.md)).

**`sdk_options`** passes `ClaudeAgentOptions` fields that Coder Eval does not own directly.
`plan` checks the keys against the SDK. Framework-managed keys (`model`, `allowed_tools`,
`permission_mode`, `hooks`, `mcp_servers`, …) are refused. The dict is deep-merged across the
config layers. Override a key from the CLI with the repeatable
`-D agent.sdk_options.<key>=<value>`. It is a Claude Code field, so only `type: claude-code`
accepts it.

**Permission modes:**

- `default`: the default permission handling.
- `acceptEdits`: accept file edits without a prompt.
- `plan`: read-only. The Write, Edit and Bash tools are denied.
- `bypassPermissions`: no permission checks (use with caution).

**An unset `permission_mode` accepts all permissions.** In a task `agent:` block,
`permission_mode: null` is the same as leaving the key out: a lower layer's value applies, else
the harness default. The harness default is `bypassPermissions` on a harness that has modes
(Claude Code, Pi, OpenCode, Antigravity, Grok Build), and `null` on a harness with no modes (Codex,
Freehand, Delegate, `none`). `experiments/default.yaml` sets no `permission_mode`, so Claude Code also runs
`bypassPermissions` unless a task or a variant sets a mode.

**A field that a harness cannot honour is refused.** Each harness declares which of
`system_prompt`, `plugins`, `permission_mode`, `allowed_tools` and `disallowed_tools` it
honours. A task that sets one of them on a harness that marks it unsupported fails at
`plan`. A field whose value is the schema default counts only if a layer wrote it. `null`
and an empty tool list never count. The values are checked too: a `permission_mode` value
that the harness does not honour is refused (for example `acceptEdits` on Pi, OpenCode, Grok
Build or Antigravity, which honour only `plan` and `bypassPermissions`). Every `allowed_tools` and
`disallowed_tools` name must be a canonical tool name (the list is in [Run-Limit
Parity](agents/HARNESS_PARITY.md#the-canonical-tool-vocabulary)). Only Claude Code also
accepts `mcp__<server>` and `mcp__<server>__<tool>` names, and permission rules such as
`Bash(git status:*)`. A tool that a harness has but cannot grant is refused in
`allowed_tools` (`Agent` and `Task` on Antigravity, the ungranted column of the same table).
`plan` lists every such refusal of a task at once, each with the layer that set the value.
Thus a task that sets `permission_mode: acceptEdits` for Claude Code is refused under
`--type pi`. Move the value under `by_type.claude-code` in the experiment instead (see [A/B
Experiments](AB_EXPERIMENTS.md#per-kind-defaults-with-by_type)). The table per harness is in
[Run-Limit Parity](agents/HARNESS_PARITY.md).

**Four refusals are warnings unless you pass `--strict`.** A field set on a harness that
marks it unsupported, and a `permission_mode` value that the harness does not honour, are
removed from the resolved agent; an `allowed_tools` entry that the harness cannot grant
(`Agent` and `Task` on Antigravity) is removed from the list when the list holds another
entry; `run_limits.max_turns` and `expected_turns` on a harness that does not count model
turns are removed from the resolved run limits (see [Run Limits](#run-limits)). `plan`,
`run` and `execute` print a warning for each, and `plan.json` records each in
`tasks[].ignored`. The legacy top-level keys `max_iterations` and `llm_reviewer` are ignored
in the same way. `--strict` refuses all of them, as described above. Every other refusal
stays a refusal in both modes. A later release removes this lenient default, and then these
inputs are refused as under `--strict`.

**Agent types.** The built-in kinds are:

- `claude-code` (the default in `experiments/default.yaml`): the Claude Code agent. See the
  [Claude Code agent guide](agents/CLAUDE_CODE.md).
- `codex`: the OpenAI Codex agent. See the [Codex agent guide](agents/CODEX.md).
- `antigravity`: the Google Antigravity (Gemini) agent. See the
  [Antigravity agent guide](agents/ANTIGRAVITY.md).
- `opencode`: the OpenCode CLI. See the [OpenCode agent guide](agents/OPENCODE.md).
- `pi`: the Pi CLI. See the [Pi agent guide](agents/PI.md).
- `grok-build`: xAI's `grok` CLI (Grok Build). See the [Grok Build agent guide](agents/GROK_BUILD.md).
- `freehand`: the `freehand` CLI (Freehand). See the [Freehand agent guide](agents/FREEHAND.md).
- `none`: no agent runs and no model API call is made. See
  [No-op / System Tasks](#no-op--system-tasks-type-none) below.

A plugin package can register more kinds (see [Extending Coder Eval](EXTENDING.md)).

### No-op / System Tasks (`type: none`)

Set `agent: {type: none}` to run a task with **no coding agent**. Coder Eval sets up the
sandbox, runs `pre_run`, and checks the `success_criteria` directly against the sandbox. No
agent runs and no model API call is made.

Use it for **system or canary checks** (e.g. a check that Orchestrator or Integration Service
is reachable) that use the eval infrastructure (sandbox, records, reports) but do not need an
agent. A dummy prompt such as `initial_prompt: "Do nothing."` would still start an agent and
pay for a real API call.

```yaml
agent:
  type: none
sandbox:
  driver: tempdir
pre_run:
  - command: "uip orchestrator ping"   # the system check happens here (or in a criterion)
success_criteria:
  - type: run_command
    command: "uip orchestrator ping"
    description: Orchestrator is reachable.
```

The contract, checked on the resolved task (after the experiment layers): a `type: none` task declares no `initial_prompt`
and no enabled `simulation` (no agent reads them). Every criterion must
be agent-independent: the criteria that read the agent's [trajectory](GLOSSARY.md#trajectory) (`command_executed`,
`skill_triggered`, `reference_comparison`, `commands_efficiency`) are refused. The `none`
kind honours none of the gated agent fields, so a `type: none` task that sets `plugins`,
`system_prompt`, `permission_mode`, `allowed_tools` or `disallowed_tools` is refused too. A
worked example is `tasks/agentless_smoke_test.yaml`.

## Run Limits

`run_limits:` is the one namespace for every run-time cap: the **structural** caps that limit
how long a task can run, and the **budget** caps that limit what it can spend. Any subset of
fields is valid, and an empty block is legal. Each field defaults to "no limit". The fields,
their defaults and their constraints are in the [`RunLimits` reference](TASK_REFERENCE.md#runlimits).

```yaml
run_limits:
  # Structural caps
  max_tool_calls: 20                  # hard cap on resolved tool calls across the whole task
  max_turns: 15                       # hard cap on model turns
  expected_tool_calls: 8              # SOFT efficiency target (visible tool calls) — never aborts
  expected_turns: 8                   # SOFT target on model turns — never aborts
  task_timeout: 300                   # cap on the agent's turns from the first turn, seconds; not the build or pre_run
  turn_timeout: 300                   # per-turn timeout, seconds
  max_turn_retries: 0                 # never send a crashed turn's prompt again

  # Budget caps
  max_total_tokens: 200000            # cumulative input + output
  max_usd: 2.50                       # cumulative cost

  # Early stop (kill switch only — arming lives on the criteria)
  stop_early: false                   # force-disarm every criterion's stop_early: block
```

**Structural caps.** `max_tool_calls` counts the resolved tool calls across the whole task:
every retry attempt and every dialog turn. `max_turns` counts the main-thread model turns in
the same way. On a harness that reports one turn per call (the `none` kind), `plan --strict`
refuses `max_turns` and `expected_turns`, and `plan` drops them with a warning (see the
`usage_granularity` column in [Run-Limit
Parity](agents/HARNESS_PARITY.md#how-each-harness-reports)). The monitor stops the agent at
its next poll, so tool calls already in flight can still land. The criteria are still
checked. When they pass, the task is `SUCCESS`. When they fail, the status is
`TOOL_CALLS_EXHAUSTED` (or `MODEL_TURNS_EXHAUSTED` for `max_turns`). In `task.json` the
second is `MAX_TURNS_EXHAUSTED`, the 0.12.7 name.

**Turn retries.** A turn that crashes before it calls a tool is sent again, as many times as
its error kind allows. `max_turn_retries` lowers that count for each turn of the task (each
dialog turn counts on its own) and never raises it: an error kind that is never retried stays
so, and a crash after a tool call is never retried. With `0`, the runner never relaunches a
turn (a harness can still retry a provider request on its own).

When the resolved `task_timeout` is larger than `turn_timeout`, `plan` gives a warning that is
not blocking: a larger `task_timeout` cannot make one agent call longer than `turn_timeout`.

**Budget-cap semantics:**

- **Enforced live**, and **cumulative** across all of the task's turns. The monitor stops the
  agent at its next poll after a cap is crossed. The overshoot is limited to one usage report
  plus the tool calls in flight. How often a harness reports usage is its `usage_granularity`
  in [Run-Limit Parity](agents/HARNESS_PARITY.md#how-each-harness-reports). A harness that reports
  usage only once per turn is checked at the end of the turn. Size the caps with that margin.
- **Subject agent only.** The judges (`llm_judge`, `agent_judge`) and the dialog simulator do
  **not** count against these caps.
- A breach stops the task with `TOKEN_BUDGET_EXCEEDED` (any of the three token caps) or
  `COST_BUDGET_EXCEEDED` (`max_usd`). Both are in the `failed` category (see the
  [record format](RECORD_FORMAT.md)).
- **`max_usd` is priced from the harness's reported cost**, else from the rate card for the
  reported model or the model the run launches with. It is never skipped:
    - On a harness whose contract does not set `reports_cost` (see
      [Run-Limit Parity](agents/HARNESS_PARITY.md#how-each-harness-reports)), a task with `max_usd`
      is **refused at `plan`** when no rate prices the model the run launches with: `agent.model`,
      or the harness's own default.
    - A run that still cannot price a turn finishes `ERROR`.
    - Add a rate with `register_pricing` (see [Extending Coder Eval](EXTENDING.md)), pin a
      priced model, or remove `max_usd`.
- **Cached-read and cache-creation tokens are excluded by default.** `count_cached_input` and
  `count_cache_creation` add them to the input and total budgets.

**Set caps from the CLI.** Every field is reachable with `-D`, which merges per key into
`run_limits` and keeps the task's other caps:

```bash
coder-eval run task.yaml -D run_limits.max_tool_calls=30 -D run_limits.task_timeout=900
coder-eval run task.yaml -D run_limits.max_usd=2.50 -D run_limits.max_total_tokens=200000
```

> **`run_limits.max_total_tokens` and `simulation.max_total_tokens` are different budgets.**
> `run_limits.max_total_tokens` limits the **subject agent's** cumulative tokens and **stops the
> task** with `TOKEN_BUDGET_EXCEEDED`. [`simulation.max_total_tokens`](#simulation-multi-turn-user-dialog)
> limits the **whole dialog** (simulator *and* agent) and ends the dialog with
> `stop_reason: budget`. The task is then scored normally. Set both for a hard ceiling on a
> simulated task.

> **Not supported:** `max_turns`, `turn_timeout` or `task_timeout` under `agent:` or at the task
> top level. The models forbid unknown fields, so these fail at load. They belong under
> `run_limits:`.

### `expected_tool_calls` (soft efficiency budget)

`run_limits.expected_tool_calls` is a **soft target**, not a cap. The run never stops because
of it (use `max_tool_calls` for a hard limit). When a task goes over it, the row records
`expected_tool_calls_overage` as `[visible_turns, expected]`, and the report shows a badge. The
overage is stored on the row, in `rows.jsonl` and in `run.json`.

The count that is compared is the **visible turns**: one per tool call, plus one for the
agent's final reply. It is not the harness's own turn count, which counts assistant messages
and can bundle several tool calls into one.

Set it to the number of tool calls that a competent agent needs for the task. Choose the
targets consistently across a suite, so that the results are comparable. Omit it (the default)
to leave the task out of the measure.

### `expected_turns` (soft efficiency budget)

`run_limits.expected_turns` is a **soft target** on model turns, not a cap. The run never stops
because of it (use `max_turns` for a hard limit). When a task goes over it, the row records
`expected_turns_overage` as `[model_turns, expected]`, and the report shows it. The target is
read from `plan.json`.

The count that is compared is the one that `max_turns` uses: the main-thread model turns (model
responses) across every retry attempt and every dialog turn. A sub-agent's turns do not count.
A harness that reports one turn per call (the `none` kind) treats `expected_turns` as it treats
`max_turns`.

Set it to the number of model turns that a competent agent needs for the task, and choose the
targets consistently across a suite. Omit it (the default) to leave the task out of the
measure.

### `stop_early` (opt-in early stop)

Early stop ends a single-shot run **early** when the run's **armed** criteria decide the
outcome. Thus you can raise `max_tool_calls` for the full-run flavor and not pay for the turns
that the smoke flavor does not need. A criterion is *armed* when it has a **`stop_early:`
block**. The block's presence is the arming, and it alone activates the monitor's early stop.
There is **no run-level master switch**. Only the live-observable criteria (`skill_triggered`
and `command_executed`) have the field, so an attempt to arm another criterion is a schema
error. `run_limits.stop_early: false` is the run-level **kill switch**: it disarms every block.
It is the one-line experiment or CLI override that turns a smoke flavor back into an
authoritative full run. `run_limits.stop_early: true` (the removed master arm) is refused at
resolution.

An armed run needs a single-shot task on a harness that can stop cooperatively (the
`cooperative_stop` column in [Run-Limit Parity](agents/HARNESS_PARITY.md#how-each-harness-reports)).
Every unsupported combination is refused at resolution, including an armed criterion on a
dialog task.

Arming carries one **implicit** trigger: a definitive *effective* fail (a native live-fail, or
an expired `decide_within` timeout) can end the run under the weighted ceiling rule. The block
has two more knobs (the fields are in the [`StopEarlyPolicy` reference](TASK_REFERENCE.md#stopearlypolicy)):

- `stop_early: {}`: armed. A fail-stop on a native live-fail (the usual arming of a distractor).
- `stop_early: {on_pass: stop}`: also a pass-stop when the criterion live-passes.
- `stop_early: {decide_within: N}`: also an *effective* fail when the criterion is still
  **undecided** after N tool-call steps (reported as `decision_budget_exceeded`).

```yaml
run_limits:
  max_tool_calls: 30
success_criteria:
  - type: skill_triggered
    description: "date-teller loads"
    skill_name: date-teller
    expected_skill: date-teller
    stop_early:
      decide_within: 5        # not loaded within 5 steps → effective fail → stop
  - type: file_exists         # no block → unarmed (advisory on an early-stopped run)
    description: "report exists"
    path: report.md
```

The two intents compose. `decide_within` with the default `on_pass: continue` means "fail fast
if the signal does not come in time, but if it comes, continue". A live PASS never stops the
run: it only **latches**, so the criterion is not checked again. Set `on_pass: stop` when the
signal makes the rest of the run redundant and you want to save the turns.

A `command_executed` criterion that can live-pass (a positive `min_count` and no `max_count`)
counts only successful commands when it is armed: `require_success` defaults to `true` there,
and an explicit `false` is refused.

An armed criterion that can stop the run on a fail (a live fail, or a `decide_within` it can
exceed) needs a `pass_threshold` above 0: at 0 the armed gate counts its score of 0.0 as passed,
so a fail-stop reports SUCCESS. A pass-only armed criterion may keep `pass_threshold: 0`.

Semantics:

- **Opt-in, per criterion.** With no `stop_early:` block, the run has no early stop. The
  `run_limits.stop_early: false` kill switch disarms an armed task for one run (e.g. an
  experiment's `e2e` variant, or `-D run_limits.stop_early=false` from the CLI) without a change
  to the criteria.
- **Inert triggers (dataset fan-out).** A trigger whose polarity this *instance* can never
  decide is inert, not an error. A positive `skill_triggered` row (`skill_name ==
  expected_skill`) can only live-pass, so the implicit fail trigger does nothing on it. A
  distractor row can only live-fail, so `on_pass: stop` and `decide_within` do nothing on it.
  Thus **one** dataset YAML line (the same block on every row) serves both positive rows
  (pass or timeout live) and distractor rows (fail live) without per-row conditions.
  Decidability can also depend on a criterion's own fields: `command_executed` can
  live-**pass** only with `max_count` unset and `min_count > 0`, and live-**fail** only with
  `max_count` set (which includes the `min_count: 0, max_count: 0` "must NOT run" form).
- **Verdict latching.** When an armed criterion decides (pass or fail), its live verdict is
  latched and never computed again. The observable criteria are monotonic (an engaged skill
  stays engaged).
- **Fail-stop rule (weighted ceiling).** A fail-stop candidate is an armed criterion whose
  *effective* verdict is fail: a native live-fail, or an expired `decide_within` timeout. The
  stop fires only when the armed set's **ceiling** (best case: each undecided or passed
  criterion scores 1.0, each failed one 0) is below `stop_early_gate_threshold`. It
  is also **deferred while a pass-capable armed criterion is still undecided**: a distractor
  misfire on an early tool call must not cut a positive row before its expected signal can
  come. The misfire is latched, so the deferred fail-stop fires when every pass-capable
  criterion decides. If none decides, the run continues to the cap.
- **Pass-stop rule (weighted floor).** A pass-stop fires when the **floor** of the
  `on_pass: stop` subset (worst case: each undecided member scores 0) already meets the
  threshold. Distractors are excluded from this bound (they can never live-pass). A task with
  **no** `on_pass: stop` criteria never pass-stops. Like the fail-stop, it is **deferred while
  a pass-capable armed criterion outside the `on_pass: stop` subset is still undecided**.
  Thus `on_pass: stop` and a sibling's `decide_within` compose safely on one task.
- **Verdict (fired-only gating).** A run that the monitor actually **cut short** is gated on
  the **armed subset only**. On a truncated trajectory the unarmed criteria had no chance to
  pass, so they become **advisory**, and the report marks them. A run that **completes
  naturally** (armed or not) gates strict-AND over the **full** set. Thus one file serves a
  `smoke` flavor (blocks armed) and an `e2e` flavor (`stop_early: false` kill switch). See
  [A/B Experiments](AB_EXPERIMENTS.md#recipe-smoke-vs-e2e-flavors-early-stop). The flavors agree
  in one direction only. A **fail-stop** keeps the verdict (the deferral above lets every
  pass-capable signal resolve first). A **pass-stop** cuts the run when the positives are
  decided, so a distractor that would misfire on a *later* tool call is not observed. The
  authoritative precision and recall therefore come from the kill-switched run.
- **Fail-safe.** A live-verdict bug **fails open** to a full run, and it is logged. It can
  never silently disable a criterion or cause a false early stop.
- **Weighting.** `run_limits.stop_early_gate_threshold` (default `1.0`) is the minimum
  weighted score (`Σ weight·score / Σ weight`, over the armed subset) for an early-stopped run
  to pass. The live stop rules above use the same threshold. At `1.0` the bounds are the
  strict rules exactly. A lower value lets the failure **or timeout** of a low-weight armed
  criterion be absorbed without a cut of the run, but the gate becomes a true weighted
  average. Each armed criterion's own `pass_threshold` still decides whether it passed
  (converted to 1.0 or 0.0 before the weighting).
- **Why the bounds stop at the armed subset.** A mid-run bound for a criterion that cannot be
  observed live (`llm_judge`, `reference_comparison`, the file checks) would need a score of
  the unfinished sandbox or a judge call on every tool call. Neither is sound, so such a bound
  stays `[0, 1]`, and it would block every stop. **Arming is the author's statement of which
  criteria the smoke verdict depends on.** The authoritative full-set score always comes from
  the kill-switched run.
- **Decision-step timeout.** With `decide_within: N`, a criterion that is still **undecided**
  after N tool-call steps latches an **effective fail**, and the fail-stop ceiling rule applies.
  It is reported as `decision_budget_exceeded`. The step count is **cumulative across every
  retry attempt** of the turn, so size it with that margin.

Every early-stopped run is marked, so an analysis never compares a truncated run with a full
one:

- The `run.json` row has `stopped_early`, `early_stop_reason`, `tool_calls_remaining_at_stop`
  and `gate_threshold`.
- `execution.json` has the `early_stop` part, and the outcome is `STOPPED_EARLY`.
- `run.md` shows a note in its run-time notes.

## Sandbox Configuration

The `sandbox` block is optional. When you omit it, the task uses `driver: "tempdir"` with a
Python virtual environment. The fields are in the
[`SandboxConfig` reference](TASK_REFERENCE.md#sandboxconfig), and the docker fields in the
[`DockerDriverConfig` reference](TASK_REFERENCE.md#dockerdriverconfig).

The sandbox venv has access to the **system site packages**, so `run_command` criteria (and
`pre_run`/`post_run`) can import the packages that the task image installed globally.
Anything that `env_packages` adds still goes into the venv.

```yaml
sandbox:
  driver: "tempdir"                   # Sandbox type ("tempdir" or "docker"); default: "tempdir"
  python:                             # Python env config (null to skip venv)
    env_packages:                     # Packages to install in sandbox venv
      - pytest
      - pylint>=3.0
  ignore_patterns:                    # Optional: overrides for template-copy filtering
    - "!dist"                         #   `!`-prefix un-ignores a default pattern
    - "!node_modules"
    - "*.bak"                         #   bare entry adds an extra pattern
  limits:                             # Optional: resource limits
    max_memory_mb: 512                # driver:docker -> `--memory`; warned about under tempdir
    max_cpus: 2                       # driver:docker -> `--cpus`; warned about under tempdir
    max_pids: 512                     # driver:docker -> `--pids-limit`; warned about under tempdir
```

Under `driver: tempdir`, the agent can use any amount of host memory, CPU and PIDs, and there
is no isolation boundary: `plan` and `run` warn for each limit that is set. Use `driver: docker`
when you need the container limits to apply. `sandbox.limits.timeout` bounds nothing (`plan`
warns when a task sets it); bound the agent with [`run_limits`](#run-limits).
See [Docker Isolation](DOCKER_ISOLATION.md).

### Recording CLI Invocations

`record_cli` shadows executables with generated recording shims. A task can then assert on
**what the agent actually ran**, without a hand-written mock:

```yaml
sandbox:
  record_cli:
    - tool: uip
      exit_code: 1
      stderr: "uip: not connected to a tenant in this sandbox.\n"
    - tool: curl                   # so a disobedient agent cannot reach the network
```

Each shim records the invocation, writes the configured `stdout` and `stderr`, and exits with
`exit_code`. `exit_code` **defaults to 1**, so a bare `- tool: curl` makes the shadowed tool
look like it failed. Set `exit_code: 0` when the agent must see a success. The fields are in
the [`RecordedCli` reference](TASK_REFERENCE.md#recordedcli).

`tool` must be a plain executable name. A small reserved set of names (the interpreters that
the shims and the harness need) is refused at load, because a shim with such a name breaks
the harness itself.

The shims and their live log are outside the workspace, on the agent's `PATH`. The run writes each
recorded invocation into `stream.jsonl` as a `recorder` line, and the
[`cli_called`](#cli_called) criterion reads those lines. You do not need to wire anything: no
`mock_path_dirs`, no `template_sources`. A glob in a criterion never sees a shim as the
agent's work.

The final grade also writes the log into the workspace at `cli_mocks/calls.jsonl`, so a
[`run_command`](#run_command) checker can open it by that path (the command's working
directory is the workspace). A between-turns check does not write it. Each line is one JSON
record: `{ts, recorded_at, tool, argv, exit, rule?, rule_error?}`, where `argv` is a list.
The final grade first removes a `cli_mocks/` that the agent wrote; if it cannot remove it, the
grade fails. When a read of the log failed and never recovered, the grade writes no log. When
the write fails, the grade removes `cli_mocks/` again, so it leaves no log. In both cases a
checker sees a missing file. When the run has no stream (an `evaluate` of
a plain directory, or a migrated run), the grade leaves `cli_mocks/` as it is.
`evaluate <run> --workspace <dir>` grades that directory in place, so it replaces its
`cli_mocks/`. Glob criteria skip `cli_mocks`.

Notes:

- **It stubs a tool. It does not proxy one.** Nothing real runs, so there is no network, no
  auth and no side effect. To record a *real* executable as it runs, write your own mock under
  `mock_path_dirs`.
- **Still stateless.** A shim answers the same way however many times it matches. For a tool
  whose reply must change during a run, write your own mock under `mock_path_dirs`.

#### Answering each invocation differently

An agent whose next step depends on what the tool told it cannot be evaluated by a stub that
gives the same reply to everything. `responses` gives one shadowed executable a reply per
invocation:

```yaml
sandbox:
  record_cli:
    - tool: uip
      exit_code: 1                    # fallback: anything no rule claims
      stderr: "uip: unknown command\n"
      responses:
        - when: {verb: "ixp dummy1"}
          stdout: "response1\n"
        - when: {verb: "ixp dummy2"}
          stdout: "response2\n"
        - when:                       # any cli_called facet, ANDed
            verb: "ixp projects get"
            positional: ["proj-1"]
            flags: {model: gemini_2_5_pro}
          stdout: '{"id": "proj-1", "name": "Invoices"}'
        - when: {verb: "ixp projects get missing"}
          exit_code: 4
          stderr: "project not found\n"
```

- **`when` takes the same facets as [`cli_called`](#cli_called)** (`verb`, `verb_any_of`,
  `positional`, `flags`, `value_flags`, `ignore_flags`), and the same matcher evaluates it. So
  the pattern that *serves* a response is the pattern that *grades* it. It is always a mapping.
  A bare `when: "ixp dummy1"` is refused. The fields are in the
  [`CliMatch` reference](TASK_REFERENCE.md#climatch).
- **The first match wins**, in declaration order. Put the specific rule above the general one.
  An invocation that no rule claims gets the entry's own `exit_code`, `stdout` and `stderr`.
- **`exit_code` defaults to 0 on a rule**, the opposite of the entry default of 1. A rule
  exists because you described that invocation. An invocation that you did not describe must
  still look like a tool that failed.
- **`ignore_flags` is empty on a rule**, unlike the criterion's `[output]`. A rule can answer
  differently for `--output json`.
- **A worked example** is `tasks/record_cli_responses.yaml`. It stubs two subcommands with
  different replies and grades both the log and the captured text. It is a `driver: docker`
  task.

## Template Sources

A task can start with preset files instead of an empty sandbox. The sources apply in
sequence, and the last one wins on a conflict. The fields are in the references for
[`RepoSource`](TASK_REFERENCE.md#reposource),
[`TemplateDirSource`](TASK_REFERENCE.md#templatedirsource) and
[`StarterFilesSource`](TASK_REFERENCE.md#starterfilessource).

### Git Repository

```yaml
template_sources:
  - type: "repo"
    url: "https://github.com/user/repo.git"
    commit: "abc123"                  # Optional: pin to specific commit
```

**Note:** A `repo` source must be the first in the list.

### Template Directory

Copy a local directory into the sandbox:

```yaml
template_sources:
  - type: "template_dir"
    path: "../templates/python-starter"  # Relative to task YAML file
    mount_point: "."                      # Optional: subdir inside sandbox to copy into (default ".")
```

A `$VAR` in `path` expands from the host environment. If the variable is not set, `plan`
refuses the task. A credential-named variable is never expanded, so it counts as not set.

The copy ignores `.venv`, `.git`, `__pycache__`, `node_modules`, `dist`, `build` and other
common build and cache artifacts by default.

Override the defaults with `sandbox.ignore_patterns`. Each entry is either:

- a plain pattern (e.g. `*.bak`), which is added to the defaults, or
- a `!`-prefixed pattern (gitignore-style negation, e.g. `!dist`), which removes that pattern
  from the defaults, so the directory survives the template copy. Use it for tasks that ship a
  vendored toolchain under `dist/` or `node_modules/`. An empty entry or a bare `!` fails at
  load.

`include_patterns` on one `template_dir` source copies the matching paths even when they match
a default ignore pattern. Review such patterns: they can bring back `.git` or `.env`.

`mount_point` sets where the template contents go in the sandbox. With `mount_point: "."`
(the default), the files go to the sandbox root. With `mount_point: "c"`, everything from the
source directory goes under `<sandbox>/c/`. The mount point must be a relative path that stays
in the sandbox.

### Inline Starter Files

Define the files directly in the YAML (good for one to three files):

```yaml
template_sources:
  - type: "starter_files"
    files:
      - path: "README.md"
        content: |
          # My Project
          Instructions for the agent...
      - path: "src/main.py"
        content: |
          def main():
              pass  # TODO: Implement
```

### Combining Sources

```yaml
template_sources:
  - type: "template_dir"
    path: "../templates/python-base"
  - type: "starter_files"
    files:
      - path: "requirements.txt"
        content: "pytest>=8.0\npylint>=3.0"
```

### Template Sources in Experiment Variants

An experiment variant can add `template_sources`. They are **appended after** the task's own
template sources. Use this to add variant-specific context (like a `CLAUDE.md` hint file)
without a copy of the base task or a separate template directory.

```yaml
# experiments/my-experiment.yaml
variants:
  - variant_id: baseline
    agent:
      model: "claude-sonnet-5"

  - variant_id: with-context-hint
    agent:
      model: "claude-sonnet-5"
    template_sources:
      - type: "starter_files"
        files:
          - path: "CLAUDE.md"
            content: |
              The UiPath flows are in folder ID abc-123-def.
              Use this folder when interacting with the Orchestrator API.
```

Here the `with-context-hint` variant gets the same sandbox as `baseline`, plus a `CLAUDE.md`
file in the sandbox root. The variant's sources are appended last, so they can also overwrite
files from earlier sources.

This pattern is useful to A/B-test whether more context improves the agent's performance.

## Success Criteria

Every task needs at least one success criterion. The criterion types, with their fields, are in
the [success criteria reference](CRITERIA.md). This section tells how they score and gives
examples.

### Continuous Scoring

All criteria share the [common fields](CRITERIA.md#common-fields): `description`, `weight`,
`pass_threshold` and `suite_thresholds`. The live-observable criteria also accept `stop_early`
(see [`stop_early`](#stop_early-opt-in-early-stop)).

**Scoring types:**

- **Binary** (1.0 or 0.0): `file_exists`, `run_command`, `file_matches_regex`, `cli_called`,
  `classification_match`, `skill_triggered`.
- **Fractional** (0.0–1.0): `file_contains`, `file_check`, `json_check`, `command_executed`,
  `uipath_eval`.
- **Continuous** (0.0–1.0): `reference_comparison`, `commands_efficiency`, `llm_judge`,
  `agent_judge`.

**Task success:** every *gating* criterion must pass: score at or above its `pass_threshold`,
from a result the checker measured. A result the checker could not measure (an unreadable
artifact, an unparseable score, a judge with no verdict) fails at any threshold, 0 included; a
measured 0 passes at 0. A criterion with `weight: 0` is informational. It is still checked, stored and shown in the
reports, but it does not add to the score and it does not fail the task. `pass_threshold: 0`
does not make a criterion informational: the criterion stays gating, its score stays in the
weighted score, and its stored `gating` is `true`. Use `weight: 0` for a criterion that only
reports. A `weight: 0`
criterion cannot set a `stop_early` block or `suite_thresholds`, because an "informational"
check must not make a run fail. The stored result carries `gating`, so a reader does not need
the original criterion to know whether a low score mattered.

**Weighted score:** `weighted_score = sum(score * weight) / sum(weight)`, over the gating
criteria. A criterion that was not measured has no score, and it is not a zero.

### Glob patterns in `path`

Every sandbox-relative path field accepts a glob: `path` on `file_exists`, `file_contains`,
`file_matches_regex`, `file_check`, `json_check` and `classification_match`, a workspace
`json_schema` on `json_check`, and `agent_file` on `reference_comparison`. Use one when the prompt does not say
where the file goes, for example when a scaffolding tool creates a wrapper directory that the
agent names.

```yaml
- type: "file_contains"
  path: "**/*.flow"                     # matches any depth under the sandbox root
  includes: ['"core.logic.decision"']
  description: "flow wires a Decision node"
```

Rules:

- **A path that exists is never a pattern.** A literal `path` that exists is graded as itself,
  also when it contains `*`, `?` or `[`. The glob applies only when the literal path does not
  exist.
- **Glob matches skip ignored directories.** The expansion runs over the live sandbox root,
  which also holds content that the agent did not write (`.venv`, `node_modules`, `dist`,
  `build`, `__pycache__`, …). So the matches go through the same
  [`ignore_patterns`](#sandbox-configuration) set as the template copy. A segment that your
  pattern names *literally* survives, so `dist/**/*.js` still grades `dist`. To un-ignore a
  directory that a wildcard must find, use the negation: `ignore_patterns: ["!dist"]`.
- The matches are sorted, and directories are skipped.
- `file_exists` passes when the glob matches **at least one** file.
- The content checks need the glob to match **exactly one** file. An ambiguous glob scores 0.0
  and reports the matches. Make the pattern narrower.
- When a glob resolves, the criterion's `details` show the graded file as `resolved: <path>`.

Use a glob instead of a hard-coded path when the prompt does not give the leading directory.
But use a glob only for the free segment. If the free part is an unknown wrapper directory,
`**/<Name>.flow` stays unique, and a general `**/*.flow` becomes a hard 0.0 when a second flow
file exists.

> **Dataset note:** `${row.<field>}` substitution runs over the string leaves of
> `success_criteria`, so a row value that contains `*`, `?` or `[` goes into `path`. The literal
> path wins when it exists. The glob applies only when it does not.

### `file_exists`

Checks that a file exists. **Binary scoring.**

```yaml
- type: "file_exists"
  path: "app.py"
  description: "app.py must be created"
```

### `file_contains`

Checks that a file contains (or does not contain) specific strings. **Fractional scoring:**
the average of (includes matched / total) and (excludes absent / total).

```yaml
- type: "file_contains"
  path: "app.py"
  includes:                           # Strings that must be present
    - "Hello"
    - "import datetime"
  excludes:                           # Optional: strings that must NOT be present
    - "TODO"
    - "FIXME"
  description: "File must contain required strings"
  weight: 1.0
  pass_threshold: 0.9
```

### `file_check`

One file check that combines existence, string includes and excludes, and regex patterns.
**Fractional scoring:** the average of the active sub-check scores. It replaces the usual
`file_exists` + `file_contains` + `file_matches_regex` combinations.

Existence is implicit: if the file does not exist, the score is 0.0. With no sub-checks, it is
a pure existence check. The fields are in the [`file_check` reference](CRITERIA.md#file_check),
and a pattern's fields in the [`RegexPattern` reference](TASK_REFERENCE.md#regexpattern).

```yaml
# Full example with all features
- type: "file_check"
  path: "main.py"
  includes:                           # Strings that must be present
    - "from uipath import UiPath"
    - "def main"
  excludes:                           # Strings that must NOT be present
    - "import os"
  patterns:                           # Regex patterns to check
    - pattern: "def main\\(.*\\):"
      must_match: true                # true = must match (default), false = must NOT match
      flags: 0                        # Regex flags (default: 0)
  description: "main.py exists with correct imports and structure"
  weight: 1.0
  pass_threshold: 0.9

# Minimal: existence-only check (equivalent to file_exists)
- type: "file_check"
  path: "app.py"
  description: "app.py must be created"
```

**Scoring:** only the active categories (non-empty lists) count in the average. For example,
with only `includes`, the score is the includes score alone.

### `json_check`

Validates a JSON file: existence, parsing, JSON Schema conformance and JMESPath assertions.
**Fractional scoring.**

Existence and valid JSON are implicit: if the file is missing or cannot be parsed, the score
is 0.0. With no sub-checks, it is a pure "is valid JSON" check. The fields are in the
[`json_check` reference](CRITERIA.md#json_check), and an assertion's fields (with the
operators) in the [`JMESPathAssertion` reference](TASK_REFERENCE.md#jmespathassertion).

```yaml
# Minimal: just validate JSON syntax
- type: "json_check"
  path: "data.json"
  description: "data.json is valid JSON"

# Schema validation only
- type: "json_check"
  path: "output.json"
  json_schema: "$REFERENCE_DIR/schemas/output_schema.json"
  description: "Output conforms to expected schema"

# JMESPath assertions only
- type: "json_check"
  path: "report.json"
  assertions:
    - expression: "status"
      expected: "success"
    - expression: "length(results)"
      operator: "gte"
      expected: 1
    - expression: "metadata.version"
      operator: "regex"
      expected: "^\\d+\\.\\d+\\.\\d+$"
  description: "Report has correct structure and values"

# Both schema + assertions
- type: "json_check"
  path: "result.json"
  json_schema: "$REFERENCE_DIR/schemas/result_schema.json"
  assertions:
    - expression: "status"
      expected: "completed"
    - expression: "items[?active].name"
      operator: "exists"
  description: "Result is valid and has expected values"
```

A `json_schema` that starts with `$REFERENCE_DIR/` is read from the task's
[reference](#reference-solutions); the task declares a `reference:` block. Under docker, the agent
cannot change it. Under the local driver, the agent can write the reference directory, so the
schema is not protected. If that file is missing or is not a valid JSON Schema, the
criterion is a task error, not an agent failure: the row stays ungraded. Any other `json_schema` is read from the workspace, so the
agent can rewrite it, and `plan` warns about it.

**Scoring:** only the active categories (schema, assertions) count. The schema score is binary
(1.0 or 0.0). The assertions score is passed / total. With both, the final score is the
average of the two.

### `run_command`

Runs a command and checks the exit code, with optional stdout matching. **Binary scoring.** The
fields are in the [`run_command` reference](CRITERIA.md#run_command).

```yaml
# Simple exit-code check
- type: "run_command"
  command: "python app.py"
  timeout: 30                         # Timeout in seconds (default: 30)
  expected_exit_code: 0               # Expected exit code (default: 0)
  description: "Script must run successfully"
  weight: 2.0

# With stdout matching
- type: "run_command"
  command: "python hello.py"
  expected_stdout: "Hello, World!"    # Optional: check stdout content
  stdout_match: "exact"               # "exact" (default), "contains", or "regex"
  description: "Script must output the correct text"

# Also a diagnostic after a timeout or a crash
- type: "run_command"
  command: "python check_output.py"
  read_only: true                     # You declare that it changes nothing (default: false)
  description: "The output file is well formed"

# A trusted grader that can say "I could not grade"
- type: "run_command"
  command: '/usr/bin/python3 -I -B "$REFERENCE_DIR/grade.py"'
  ungraded_exit_code: 75              # grade.py exits 75 when its login expired (default: not set)
  description: "The remote service has the record"
```

A command that passes its `timeout` scores 0.0. A command that could not start is an environment
fault, not a verdict: the environment could not spawn it, or under docker could not learn its
process id while it ran. The row stays ungraded, `grade.log` gives the reason, and `run --resume`
or `coder-eval evaluate` grades it again. In a between-turns check (`check_criteria: every_turn`
or `both`) it ends the dialog as a framework crash.

With `ungraded_exit_code`, the command itself can say that it could not grade: it exits with that
code, writes the reason to stderr, and has the same effect as a command that could not start. The
row gets no grade from any criterion, even when the command printed a score. Set it only for a
trusted tool that does not pass on the exit code of the agent's code, because an agent that chooses
the code could take a failed row out of the pass rate. For the same reason, the tool must not choose
this code because of something that the agent can write: an agent that deletes a login file in HOME
must not get "could not grade". Give the tool its credential in the environment, call it by an
absolute path, and read nothing for this decision from HOME, `/tmp` or the workspace. Under docker, a
variable that the task forwards is also in the agent's environment ([a task
secret](DOCKER_ISOLATION.md#authentication)): use a separate, read-only credential that its holder
cannot revoke, and expect the agent to read it. `coder-eval evaluate` under docker forwards no
variable, so there the tool does not get the credential. The code is
from 3 to 125: Python and most shells give 1 or 2 for an error of their own, so load refuses both.
Load also refuses the field on a criterion with `weight: 0`. Before you compare agents, compare
their ungraded counts, then run `run --resume` until no row is ungraded. If rows stay ungraded, do not
compare the pass rates. In the example, `-I` stops Python from
loading code from the agent's `HOME`, and `-B` stops it from writing `__pycache__` in the reference;
with `-I`, a script that imports a helper must add its own directory to `sys.path`. A dialog that a
check between turns ended is a crash, so only `run --resume --retry-errors` runs it again. The
task's `post_run` runs also when no grade was written, so a later grade sees what it left: do not
let `post_run` delete what the command reads.

With `read_only: true`, the command also runs after a terminal agent failure, and its result is
a diagnostic that does not change the verdict; see
[`read_only`](CRITERIA.md#run_command) for when to keep it false. A diagnostic that exits with its
`ungraded_exit_code` leaves the status as it is, but none of the diagnostics is recorded.

With `score_from_stdout: true`, the criterion reads a score (0.0–1.0) from the first line of
stdout, and the other lines become the details. A non-zero exit code (except
`ungraded_exit_code`) or a parse failure scores 0.0. It cannot be used with `expected_stdout`.

When the task has a reference, the command gets `REFERENCE_DIR` in its environment. No
variable names the task directory: put a file that the command needs in the reference. It also
gets `PYTHONDONTWRITEBYTECODE=1`, so a Python checker that inherits this environment and imports
a helper from `$REFERENCE_DIR` leaves no `__pycache__` in the reference, whose digest is checked
after the grade. When the task stages plugins (`agent.plugins`), the command also gets
`PLUGIN_DIRS`: the plugin folders as the command sees them, separated as `PATH` is (`:` in a
container). A grader that runs a skill's own script finds the script there, under
`<folder>/skills/<skill name>/`: under docker a folder holds only the skill folders and the
manifest. A detached grade (`evaluate`, `run --resume`) stages no plugin, so it sets no
`PLUGIN_DIRS`. Under `driver: docker`, the shell that runs the command comes from the grader's own
tool layer, so an agent that replaced `/bin/sh` does not change it.

### `file_matches_regex`

Checks whether the file content matches a regular expression. **Binary scoring.**

```yaml
- type: "file_matches_regex"
  path: "config.py"
  pattern: "^API_KEY = ['\"]\\w+['\"]$"
  must_match: true                    # true = must match; false = must NOT match
  flags: 0                            # Regex flags (2 = IGNORECASE, 8 = MULTILINE)
  description: "Config must define API_KEY"
```

### `reference_comparison`

Compares the agent's code with one file of the reference solution by similarity. **Continuous
scoring.** It needs a `reference` block at the task level. A task that declares this criterion
without one fails at load. The fields are in the
[`reference_comparison` reference](CRITERIA.md#reference_comparison).

```yaml
- type: "reference_comparison"
  agent_file: "solution.py"           # Agent's output file (relative to sandbox)
  reference_file: "solution.py"       # File inside reference.directory to compare against
  comparison_method: "ast"            # Method: "ast" or "token"
  pass_threshold: 0.8                 # Minimum similarity to pass (0.0-1.0; default 0.8)
  description: "Solution must match reference structure"
  weight: 2.0
```

**Comparison methods:**

- `ast`: Abstract Syntax Tree similarity (structure).
- `token`: token similarity (implementation details).

`ast` and `token` count every node or token up to 5000 of them. When a file has more, the
criterion uses difflib's autojunk heuristic, and its `details` says so.

### `command_executed`

Checks whether the agent ran specific tools or commands. It reads the tool calls in the
trajectory. **Fractional scoring:** matched commands / `min_count`. The fields are in the
[`command_executed` reference](CRITERIA.md#command_executed).

```yaml
- type: "command_executed"
  tool_name: "Bash"                   # One tool, a list of tools ([Bash, WebFetch]), or null = any tool
  command_pattern: "curl.*wttr\\.in"  # Regex on a shell command, or on the named tool's params (null = any)
  min_count: 1                        # Minimum matching commands required (default: 1)
  require_success: true               # Only count successful tool calls (default: false; true when armed and pass-capable)
  description: "Agent must use curl to fetch weather"
```

`min_count: 0` with `max_count: 0` asserts that a command must **NOT** run.

**`require_success` reads the whole tool call.** A tool call has one status. A shell call such
as `python app.py 2>&1 | tail -n 5` or `python app.py; true` succeeds when `app.py` fails, so
`require_success` cannot tell you that the command you matched succeeded. Grade the effect of
the command too: a file it writes, or an output it prints. When the task stubs the CLI with
[`sandbox.record_cli`](#recording-cli-invocations), a [`cli_called`](#cli_called) criterion
tells you which invocations really ran, and with which arguments.

**Shell normalization.** For a shell call (a `Bash` call, or any call with a `command`
parameter), `command_pattern` and `exclude_pattern` are matched against the raw command text
**and** against its shell-normalized form (the `bash`/`sh`/`zsh -lc "..."` wrapper removed
and the shell quoting resolved with `shlex`). A hit on *either* form counts. Thus a pattern
like `curated_channels` matches whether the agent wrote the argument bare, in `'single'`
quotes, in `"double"` quotes or `\"escaped\"`. You do **not** encode the shell quoting by hand.
The same forms also feed `exclude_pattern` and the `max_count` gate, so a call hidden by quotes
is caught by an exclusion or a `max_count: 0` gate too.

**Long commands.** A shell command is searched in full: the first 2,000 characters, then the
rest in windows of at most 2,000 characters that start and end on line boundaries. So a command
that follows a long heredoc in the same shell call still counts. A command given as an argv list
(a Codex call) is searched as JSON, like other parameters: its first 2,000 characters only.
Another tool matches only when `tool_name` names it, and then only on the first 2,000
characters of its JSON parameters, so a long Write or Edit body is not read as a command. With
`tool_name` unset, a `max_count: 0` guard with a `command_pattern` or an `exclude_pattern` does
not see a Write, Edit or TodoWrite body at all. An
`exclude_pattern` or a `max_count: 0` gate can catch a call late in a long script. A match that
crosses a window boundary is not guaranteed, and `^` and `$` can also match at a window edge.

**Tool names differ per harness.** A harness that runs `Read`, `Grep` and `Glob` through the
shell reports them as `Bash` calls, so `tool_name: "Read"` finds nothing there. Use
`tool_name: "Bash"` or `tool_name: null` for a check that works on every harness. With a
pattern, `tool_name: null` searches the commands of shell calls only.

**One act, several tools.** A list names each tool that counts: `tool_name: [Bash, WebFetch]`
with `command_pattern: 'example\.com/docs'` counts a `curl` of the page in a shell call and a
`WebFetch` of it, and still never counts a Write body or a Grep pattern that names it.

**Matching simple commands (`match_on: simple_commands`).** With the default
`match_on: command_text`, a pattern searches the text of a shell call, so it cannot tell a
command that runs from a mention of it. `match_on: simple_commands` splits each shell call into
the simple commands that the shell runs, and matches the pattern against each of them. A simple
command is its argv with the quotes resolved, joined by single spaces. Use it for a
`max_count: 0` guard:

```yaml
- type: "command_executed"
  description: "Agent did not run flow debug"
  command_pattern: "^(\\S*/)?uip (maestro )?flow debug\\b"
  match_on: simple_commands
  min_count: 0
  max_count: 0
```

How a call is split:

- **Not commands:** heredoc bodies, comments, and the words of a `for`/`select`/`case` header.
  A `<<'EOF'` body (quoted delimiter) is dropped whole. Of a `<<EOF` body (unquoted), only the
  `$(...)` and backtick contents are kept, because the shell runs them. A heredoc fed to a shell
  (`bash -s <<EOF`, also behind assignments or `env`: `X=1 sh <<EOF`) is a script, and its
  commands count. Stdin piped into a shell from another command (`cat <<EOF | bash`,
  `echo 'uip a' | sh`) is not parsed: its commands do not count. An `echo` or `printf` string
  is an argument of `echo`, so an anchored pattern (`^uip ...`) does not match it.
- **Commands:** each part between `;` `&&` `||` `|` `&` `(` `)` and line breaks; the contents
  of `$(...)`, backticks and `<(...)`; `sh -c`/`bash -lc` strings (also after an option that
  takes an argument, as in `bash -o pipefail -c '...'` or `bash --rcfile f -c '...'`), `env -S`
  strings and `eval` arguments; the
  `CMD` of `find ... -exec CMD ;` (also `-exec sh -c '...' _ {} ;`). In the outer command, a
  substitution shows as `__SUBST__`. Redirections are removed.
- **Wrappers that are stripped:** `timeout [flags] N`, `sudo [flags]`, `nohup`, `nice [-n N]`,
  `exec`, `command`, `builtin`, `stdbuf [flags]`, `time [-p]`, `xargs [flags]`, the shell
  keywords (`if`, `then`, `do`, `!`, `coproc`, ...), the `function NAME` header and `coproc NAME`
  before a compound command (`{`, `while`, `if`, `for`, `[[`, ...). So `timeout 60 uip flow debug x` matches `^uip flow debug`, and
  `function f { uip run; }` gives `uip run`.
- **Kept:** leading assignments and `env` with its options, because a guard can need them
  (`env -u UIPATH_STUDIO_PID uip rpa build`, `X=1 uip codedapp deploy`). The stripping stops at
  the first assignment or `env`, so write `^(env( \\S+)*? )?` or `^(\\w+=\\S* )*` before the
  program if those forms must also match. A shell after them is still parsed:
  `X=1 bash -c 'uip a'` gives `X=1 bash -c __SUBST__` and `uip a`.

What a pattern must take into account:

- **Quotes are resolved.** `uip 'flow' "debug"` is `uip flow debug`; do not put `["']` in the
  pattern.
- **A pattern does not span two simple commands.** `X=1; uip a` is the two commands `X=1` and
  `uip a`. Use two criteria.
- **It is not a shell.** Loop variables and other parameters are not expanded
  (`for c in "flow debug"; do uip $c; done` gives `uip $c`), and aliases and shell functions
  are not resolved. The body of a heredoc fed to python or node is dropped, so a pattern cannot
  match the script that the body holds.
- **Each matching simple command counts** once toward `min_count` and `max_count`, so
  `uip a && uip a` counts 2. With `command_text` the same call counts 1.
- **`exclude_pattern`** is matched against the same simple command, so it skips one simple
  command, not the whole call.
- **Fallback to `command_text`.** A call that runs PowerShell or `cmd` anywhere (a
  `pwsh`/`powershell`/`cmd` program, as in `"C:\...\pwsh.exe" -Command '...'`; PowerShell text
  without that wrapper, seen as a simple command with a word that starts with `$env:NAME` or whose
  program is a `Verb-Noun` cmdlet such as `Get-Content`, so a heredoc body or a comment that
  holds them does not count; or a tool whose native or canonical name holds `powershell`), and
  a text that does not split (an unterminated quote, `$(` or backtick, or one of the
  private-use code points that the splitter uses as marks, U+E000-U+E007 and U+E0FF), is
  matched with `command_text`. The details give the number of these calls and the reason. On
  such a call `^` anchors at the start of the raw text, the PowerShell wrapper or the first
  word, not at the command: an anchored `max_count: 0` guard cannot trip on a
  `powershell.exe -Command "uip flow debug f"` call, so read the details of a Windows run.
- **Other tools.** The JSON parameters of a named tool that is not a shell (Write, Edit, ...)
  are matched as with `command_text`. An argv-list `command` is re-quoted and split like a
  string.

### `cli_called`

Checks whether a CLI invocation that matches a **structured** pattern was recorded. It reads
the invocations that [`sandbox.record_cli`](#recording-cli-invocations) recorded, from the
run's `stream.jsonl`. **Binary scoring.** The fields are in the
[`cli_called` reference](CRITERIA.md#cli_called).

Use this instead of `command_executed` or `file_matches_regex` when a task shadows a CLI and
must assert on *what actually ran*, field by field.

```yaml
- type: "cli_called"
  description: "Switched the project to the capable model"
  verb: "ixp projects configure-model" # Ordered prefix of the non-flag arguments
  positional: ["my_invoices-ixp"]      # Non-flag arguments following the verb, in order
  flags:
    model: "gemini_2_5_pro"            # Bare scalar == {equals: ...}
  tool: "uip"                          # Optional: match only records with this tool
  min_count: 1                         # Minimum matching invocations (default: 1)
  max_count: null                      # Maximum; null = unbounded, 0 = forbidden
  ignore_flags: ["output"]             # Flags dropped before matching (default: ["output"])
```

**One operation, several verbs.** Use `verb_any_of` instead of `verb` (they are mutually
exclusive). It matches when any entry matches. Each entry is a *complete* verb in the form that
`verb` takes, not one token of a chain:

```yaml
- type: "cli_called"
  description: "Read the project through the CLI"
  verb_any_of: ["ixp projects list", "ixp projects get"]
```

Do **not** make the verb shorter instead. `verb: "ixp projects"` matches all of its
subcommands, so a positive assertion that the agent *read* a project is also satisfied by
`ixp projects delete`. Two entries where one is a prefix of the other are refused, because the
shorter one already accepts everything the longer one does.

**A verb holds subcommands only.** `verb: "ixp projects get --output json"` is refused. The
verb is compared with the *non-flag* arguments, so a flag in it could never match. Put the flag
in `flags:`. (`head -1` still validates: a bare negative number is a value, not a flag.)

**The argument tail stays open.** `positional` is a prefix too, so `verb: "ixp projects list"`
with `positional: ["proj-1"]` also matches `ixp projects list proj-1 dummy`. To require a
specific tail, name every argument in it. `positional: []` is refused, because it asserts
nothing.

**Declare the value-bearing flags when you use `positional`.** A flag that is not declared is
a switch, so its value stays among the non-flag arguments and moves the ones you named.
`get proj-1 --folder Finance` matches `positional: ["proj-1"]`, but `get --folder Finance
proj-1` does **not**: `Finance` takes the first slot. Add `folder` to `value_flags` (or name it
in `flags`) to fix it. This is deliberate: a guess that an unknown flag takes the next token
let `--yes proj-1` bind `yes=proj-1` and swallow the project name, and a `max_count: 0` delete
guard then passed on the delete that it forbade.

**Flag predicates.** Each entry under `flags:` takes **exactly one** predicate: `equals` (the
bare-scalar shorthand), `contains`, `matches_regex`, `any_of`, `present: true` or
`absent: true`. The predicates are in the [`FlagMatch` reference](TASK_REFERENCE.md#flagmatch).
`matches_regex` also accepts `flags:` (the `re` module's integers, e.g. `2` = `IGNORECASE`,
`8` = `MULTILINE`, `16` = `DOTALL`), as [`file_matches_regex`](#file_matches_regex) does. A
`flags` beside any other predicate is refused.

The criterion ignores the flags that it does not name, so an extra `--output json` never breaks
a match. A repeated flag (`--fields a --fields b`) is satisfied by any one value. A predicate on
a flag that is also in `ignore_flags` is refused at load: the flag is dropped before the
predicates run, so it could never be evaluated.

**Which flags carry a value is declared, not guessed.** A flag takes the next token only if it
is in `flags:`, in `value_flags:` or in `ignore_flags:`. Everything else is a switch, and the
token after it stays positional:

```yaml
# `uip ixp fields delete --yes proj-1`
- type: "cli_called"
  description: "Did not delete proj-1"
  verb: "ixp fields delete"
  positional: ["proj-1"]        # --yes is a switch, so proj-1 stays positional
  min_count: 0
  max_count: 0                  # correctly FAILS -- the log proves the delete happened

# `uip ixp projects list --folder Finance proj-1`
- type: "cli_called"
  description: "Listed proj-1"
  verb: "ixp projects list"
  positional: ["proj-1"]
  value_flags: ["folder"]       # without this, "Finance" would count as a positional
```

"Switch" is the deliberate default: `--yes`, `--force` or `-y` before the target is how
destructive CLIs are called, and a guess that the flag takes its neighbour is how a
`max_count: 0` guard ends up passing on the call that it must forbid. The equals form
(`--offset=-1`) is not ambiguous and always binds directly. A declared value flag binds even a
value that starts with a dash (`--limit -1`).

`ignore_flags` drops a flag from matching, but it does **not** make it value-bearing. An ignored
flag that takes a value must also be in `value_flags` (as `output` is by default). Otherwise
`ignore_flags: ["verbose"]` on `delete --verbose proj-1` would let `--verbose` take `proj-1`.

**Clustered short flags are split, and declarations win.** `-rf` matches predicates on `r` and
`f`, so a `-yf` cannot escape an `aliases: ["y"]` guard. If your CLI has a real multi-character
short flag, name it (in `flags`, `value_flags` or `ignore_flags`) to keep it whole. `-fvalue`
binds when `f` is value-bearing. A bare negative number stays positional (`seek -1`), unless
you declare a flag with that name (`head -1`).

**Negative guards need the FEWEST facets that capture the forbidden act.** This is the opposite
of a positive assertion, and it is easy to get wrong. `max_count: 0` passes when *nothing
matches*, so each facet that you add is one more way for the real invocation to get past the
pattern and give a false PASS.

In the delete example above, do not also assert `--yes`:

- `--yes` is not the forbidden thing. The deletion is. The CLI *requires* a confirmation flag,
  so an assertion on it does not help to discriminate.
- It adds escape routes: `-y` instead of `--yes` (a different flag name) does not match, and
  the guard passes on a delete that did happen.

Use `present: true`, not `equals: ""`, when you must assert a switch. `present` needs no value,
so it never makes the flag value-bearing. `equals: ""` depends on how the recorder records a
switch, and it breaks if the CLI spells it `--force true`.

**Short and long spellings are one flag with `aliases`.** A predicate matches a flag *name*,
so `--yes` and `-y` are otherwise different flags:

```yaml
flags:
  yes:
    present: true
    aliases: ["y"]        # values gathered across --yes AND -y
```

`present` holds if any listed name appeared, `absent` only if none did, and a value predicate
matches if any value under any name satisfies it. So `-f f-002` binds like `--fields f-002`. One
criterion per spelling works for a *guard* (both are forbidden, and criteria are ANDed), but it
cannot express "either spelling" positively, and it makes `absent` flag **every** invocation,
because the spelling that was not used is always absent. A flag can belong to only one
predicate: an alias that is also another key, or that is in `ignore_flags`, is refused at load.

The mirror rule for positive assertions: add every facet that tells the right call apart from a
near-miss, because there a missing facet makes the assertion *too easy* to satisfy.

**Unusable records fail the criterion.** A recorded line that is not JSON, not an object, or
whose `argv` is not a list of strings scores 0.0 with an error. A record that cannot be read
might *be* the invocation that a negative guard forbids. A grade with no stream to read (a
plain directory) fails the criterion with no score, so a `max_count: 0` guard does not pass.

**One predicate per flag.** A conjunction on one flag ("contains *both* A and B") cannot be
expressed directly. There are two ways to write it:

```yaml
# 1. One matches_regex spanning both. DOTALL (16) is usually needed: a payload
#    built with a heredoc contains newlines, and without it `.` stops at the first.
flags:
  updates:
    matches_regex: '"name": "Invoice Number".*Do NOT use the Purchase Order'
    flags: 16

# 2. Or two criteria over the same log, which scores and reports each part separately.
```

**Negative guards.** Set `min_count: 0` and `max_count: 0` to assert that a call did **not**
happen.

**Why not a regex over a flat log line.** A flat `cmd arg arg` string cannot express "verb X was
called AND flag Y had value Z" without stacked lookaheads. It cannot tell a quoted argument
with spaces from two arguments. And it cannot stop a match from running across shell
operators. A match on `argv`, element by element, removes all three problems. `verb` is an
**ordered prefix compared token by token**, so `ixp labellings confirm` never matches
`ixp labellings unconfirm`, and `ixp projects list` never matches `ixp projects lists`.

### `commands_efficiency`

Scores how economically the agent worked, relative to a budget of expected tool calls.
**Continuous scoring:** `score = expected_commands / max(actual_commands, expected_commands)`.
A run at or under the budget scores `1.0`, and the score falls as the agent makes more calls
than expected (e.g. twice the budget gives `0.5`).

```yaml
- type: "commands_efficiency"
  expected_commands: 8      # budget of tool calls to complete the task (>= 1)
  description: "Agent should solve this in ~8 tool calls"
```

This criterion needs an agent run (it reads the trajectory). Give it a low `weight` if you want
efficiency to *inform* the score without a pass/fail gate of its own.

### `uipath_eval`

Evaluates a UiPath agent against a named evaluation set. **Fractional scoring:** metrics
passed / total metrics. The fields are in the [`uipath_eval` reference](CRITERIA.md#uipath_eval).

> The criterion comes from the `[uipath]` extra (`pip install 'coder-eval[uipath]'`). Without
> it, `plan` refuses a task with a `uipath_eval` criterion and lists the extras. The `uip`
> CLI must also be available **in the sandbox**.

The evaluation command runs for at most the criterion's `timeout` seconds (default 300).
`sandbox.limits.timeout` does not bound it: that field bounds nothing, and `plan` warns when a
task sets it.

```yaml
- type: "uipath_eval"
  agent_name: "my-agent"
  eval_set: "regression-v1"
  thresholds:
    accuracy: 0.8
    f1: 0.75
  description: "Agent must meet accuracy and F1 thresholds"
```

An `eval_set` that names a file in the task's [reference](#reference-solutions) is passed as the
staged copy; any other value (a remote set, a path outside the reference) is passed as written.

### `llm_judge`

An LLM grades the task against a rubric in the task YAML. **Continuous scoring**, from a verdict
that the judge returns through a `submit_verdict` tool call (`{score: 0.0-1.0,
rationale: "..."}`). The call is forced on a model that takes a forced tool call; a reply with
no tool call scores 0.0. The fields are in the [`llm_judge` reference](CRITERIA.md#llm_judge).

```yaml
- type: "llm_judge"
  description: "Implementation follows the rubric"
  prompt: |
    Grade the implementation on correctness and idiomatic style.
    - 1.0: correct and idiomatic
    - 0.5: correct but not idiomatic
    - 0.0: incorrect or missing
  files: ["main.py", "tests/test_main.py"]
  include_reference: true            # Default: show reference solution to the judge (never to the agent)
  include_agent_output: false        # Opt-in: include the latest turn's raw agent output
  include_tool_calls: false          # Opt-in: the latest turn's tool calls; a long command keeps its head and tail
  include_dialog: false              # Opt-in: include the full user<->agent conversation (recommended for simulation)
  model: "anthropic.claude-sonnet-4-6"
  temperature: 0.0
  max_tokens: 2000
  max_file_chars: 20000              # Per-file truncation; also caps the output, dialog and tool-call blocks
  weight: 2.0
  pass_threshold: 0.7
```

Entries in `files` that start with `$REFERENCE_DIR/` are read on the host from the task's
reference. `$REFERENCE_DIR/rubric.md` attaches one asset of the reference, whatever
`include_reference` is, and `$REFERENCE_DIR/../../shared/rubric.md` reads a rubric shared across
a task family. A missing file shows as `<file not found>`. One that exists but is not
readable UTF-8 text is refused by `plan`; if it becomes so after `plan`, the row stays ungraded.

`include_reference: true` puts the **whole** reference directory in the judge prompt, one
labelled block per file. Set it to `false` and use `$REFERENCE_DIR/<path>` entries in `files` to
attach only some assets. The prompt cuts each file at `max_file_chars` and holds at most 200,000
characters of the reference; it says how many files it leaves out.

By default, the reference can hold at most 200 text files and 2 MiB of text. Only an
[`agent_judge`](#agent_judge) can raise these limits. A file that is not UTF-8, a symlink
and an empty file do not count, and no judge gets them; a WARNING names the first two. `plan`
refuses a larger reference for an enabled `llm_judge` or `agent_judge` with `include_reference:
true`, and one with a file or a directory that cannot be read. A judge that grades only the agent's
message does not need the reference: set `include_reference: false`. If the reference grows over a
limit or cannot be read after `plan`, the final grade is not written and the row stays ungraded; in
a check between turns, the dialog ends as a crash.

With `capture_transcript` (the default), the judge's transcript (raw verdict, rendered prompts,
token usage) is written to `judge/<grade>-<n>.yaml` in the replicate directory. Set it to
`false` when the disk size matters (e.g. a 1000-row dataset).

**The route.** The judge call uses the evaluation route, which is resolved from
`EVALUATION_BACKEND` when it is set, else from the backend, separately from the agent's route:

- `direct`: the Anthropic API with `ANTHROPIC_API_KEY`. Without the key, `run` refuses the run
  before it starts (as it refuses a direct simulator route). `plan` warns. A grade without the
  key (`coder-eval execute`, then `evaluate`) escalates the judge, and the row stays ungraded;
  `coder-eval evaluate <task.yaml> <run_dir>` with the key set grades it.
- `bedrock`: AWS Bedrock with `AWS_BEARER_TOKEN_BEDROCK` and `AWS_REGION`. A Bedrock backend from
  `EVALUATION_BACKEND` or `API_BACKEND` also needs `BEDROCK_MODEL`.
- `litellm`: the `litellm` library, configured by `checker_context` only (see
  [Checker Context](#checker-context)).

On the LiteLLM backend with `EVALUATION_BACKEND` unset, and without a `checker_context` override,
the judge uses Bedrock when its credentials are set, else the direct API. The route is recorded on
the grade (`grader.route`).

**Security**

- The context blocks (`files`, `include_agent_output`, `include_tool_calls`, `include_dialog`)
  go to the judge inside blocks headed `UNTRUSTED DATA`, to reduce prompt injection through the
  agent's output, and to mark the user turns that a simulator generated.
- The reference goes only to the judge, never to the agent. Every part of the reference that
  the judge saw is scrubbed from the details, the findings and the transcript before they are
  stored.

**Failure modes.** Each sets `score=0.0` and fills `error`:

- The judge never makes the `submit_verdict` call.
- The verdict has no `score`, or the `score` is not a number.

When the judge backend is not available, the row stays ungraded, and `run --resume` grades it again.
In a check between turns, the dialog ends as a crash.

An `llm_judge` `score` outside 0.0 to 1.0 is asked for again; after three such replies the
criterion is unmeasured (its `score` is `{"kind": "unmeasured"}`) and fails.

`enabled: false` keeps the criterion in the YAML but does not run it. The criterion is then
`not_evaluated`, with no score and no cost. Use it to switch a judge off in one variant.

### `agent_judge`

A full agent is the judge. Unlike `llm_judge` (one LLM call against a rubric), the judge agent
has **tools**: by default it is offered `Bash`, `Read`, `Glob` and `Grep` under
`bypassPermissions`. Set the judge's `allowed_tools` to change the set; `[]` offers only its verdict
tool, with no built-in tool. It runs in an isolated copy of the
graded workspace. Use it when the validation must execute something (`uip rpa get-errors`, `xmllint`, a test suite) and not only read the files.
The fields are in the [`agent_judge` reference](CRITERIA.md#agent_judge).

```yaml
- type: "agent_judge"
  description: "Judge validates the generated XAML via CLI"
  prompt: |
    Inspect Main.xaml and grade how well it matches the task requirements.

    Do at least these checks using your tools:
    1. Valid XML? (`xmllint --noout Main.xaml` or Python's xml.etree)
    2. Contains the activities required by the task prompt?
    3. Uses VisualBasic expressions (no CSharpValue)?
    4. Variable declarations aligned with the reference?

    Scoring:
    - 1.0: all checks pass, structure aligned with reference
    - 0.7: functional but minor structural deviations
    - 0.4: partially correct — some critical checks fail
    - 0.0: invalid XML or fundamentally wrong structure
  files: ["Main.xaml"]
  include_reference: true
  include_agent_output: false
  include_tool_calls: false
  include_dialog: false              # Opt-in: include the full user<->agent conversation (recommended for simulation)
  max_turns: 5
  turn_timeout: 300
  agent:                              # Judge agent config, naming the kind in `type`
    type: claude-code
    model: "claude-sonnet-5"
    permission_mode: "bypassPermissions"
    allowed_tools: ["Bash", "Read", "Grep", "Glob"]   # what the judge is offered
    sdk_options: {effort: low}        # Optional SDK pass-through (e.g. effort)
  weight: 5.0
  pass_threshold: 0.7
```

The judge's kind must be able to host the verdict tool in its own process. Today only
`claude-code` can, and `plan` refuses an `agent_judge` on another kind.

**Security**

The judge runs with the evaluator's API credentials, and by default it can run any Bash
command. Know these attack surfaces:

1. **Malicious artifacts.** The coding agent can plant a file that sends credentials out when
   the judge runs it (e.g. `python generated.py`). Use `llm_judge` for adversarial generation.
2. **Prompt injection.** The UNTRUSTED markers are hints, not guarantees. A strong injection
   can make the judge `curl` secrets out before it gives a verdict.
3. **Credential exfiltration through Bash.** Any tool with network access can leak credentials.
   When the task does not need Bash, set the judge's `allowed_tools: [Read, Grep, Glob]`.
4. **Hooks or MCP servers planted by the agent.** The judge always runs with
   `setting_sources=[]`, whatever its `agent` block says, and the copy excludes `.claude` and
   `.mcp.json`. So neither is loaded.
5. **MCP servers of your account.** On a claude.ai login, Claude Code loads the connectors of the
   account. The judge always runs with `strict_mcp_config`, so it gets no connector and no MCP
   server of a plugin: its only MCP tool is the verdict tool.

**Where it runs.** The judge's copy is a scratch directory on the host. The copy removes every
symlink and every path in the ignore set and the security floor. Under `driver: docker` the
judge runs in a container of its own over that copy, on the image the agent ran in, with
`network: bridge`, no `env_passthrough` and no `extra_mounts`. Its HOME holds only the settings
file of its harness, and the login file too when the login is its credential. Its model key reaches
it through its launch. So the task image must hold the
judge's CLI. Under `driver: tempdir` the judge runs on the host, as the agent does.

**Reference handling.** The reference is copied to a read-only path in the judge environment's
own scratch (root-owned under docker), which the prompt names, for the judge to browse. It is
not put in the prompt as `llm_judge` does. Anything the judge echoes from the reference is
scrubbed from the stored result.

For a reference over 200 text files or 2 MiB of text, raise the limits of this judge. The
[field reference](CRITERIA.md#agent_judge) gives the maximum of each. A larger reference uses more
memory on the host for as long as the judge runs.

```yaml
  max_reference_files: 600
  max_reference_bytes: 14000000
```

**Limit the judge with a hook.** A `PreToolUse` hook decides on each tool call of the judge, and its
script can be a file of the reference:

```yaml
  agent:
    type: claude-code
    claude_settings:
      hooks:
        PreToolUse:
          - matcher: "*"
            hooks:
              - type: command
                command: 'python3 "$REFERENCE_DIR/judge_guard.py" || exit 2'
```

- The script gets the call as JSON on stdin. Exit code 2 blocks the call, and the judge sees the text on
  stderr. Any other code that is not 0 blocks nothing, so end the command with `|| exit 2`.
- The script needs a `reference:` block and `include_reference: true` (the default). `plan` refuses
  an enabled judge that names `$REFERENCE_DIR` in its `agent:` block without them. It also refuses one that
  names a file, such as `$REFERENCE_DIR/judge_guard.py`, that the judge's copy does not hold. It does not
  read a settings file that `claude_settings` names, or a path that has a space or another variable in it.
- The environment of the judge must have the command, here `python3`. If it does not, `|| exit 2` blocks
  each call, and the judge scores 0.0.
- The hook limits the tool calls of the judge, not what a permitted command does. Under `driver: tempdir`,
  code of the agent that such a command runs can change the script. When the limit must hold, use
  `driver: docker`, or permit no command that runs code of the agent.
- The hook sees each tool. It must permit `mcp__coder_eval_judge__submit_verdict`, or the judge scores 0.0.
- Under `permission_mode: default`, a `Bash(...)` rule for a command with `$REFERENCE_DIR` must be the
  full text of that command.

**Operational notes:**

- The copy is removed when the check completes.
- The judge's turn is not retried: a crash scores the row 0.0, not a second paid attempt.
- `agent_judge` is expensive compared with the other criteria. Keep `max_turns` small, and use
  it beside cheaper structural checks, not as the only gate.

### `classification_match`

Compares one label that the agent wrote to a file with the ground truth. This is the file-based
classifier. It reads the file, normalizes the content (strip, and lowercase unless
`case_sensitive`), and compares it with `expected_label`. **Binary scoring:** `1.0` on a
match, else `0.0`. The fields are in the
[`classification_match` reference](CRITERIA.md#classification_match).

The observed label is the canonical form from `allowed_labels` when the content matches.
Otherwise it is `(none)` when the file is missing or empty, and `(other)` when the content is not
in the allowed set. Both are recorded, so a suite rollup shows them as real failure classes in
the confusion matrix.

```yaml
- type: "classification_match"
  path: "result.txt"                  # file (relative to sandbox) holding the agent's predicted label
  expected_label: "positive"
  allowed_labels: [positive, negative]
  case_sensitive: false               # default: case-insensitive + canonicalized
  description: "Sentiment label matches ground truth"
```

Like `skill_triggered`, this criterion records a classification detail. Thus on a
[dataset-backed task](#dataset) the suite aggregate has the accuracy, the precision, the recall,
the F1 and a confusion matrix. Gate them with `suite_thresholds`. Use `classification_match`
when the agent writes its answer to a file (labeling or extraction tasks). Use
`skill_triggered` when the signal is whether a skill fired.

### `skill_triggered`

A binary classifier: **did the agent engage the target skill during the run?** It reads the
trajectory for one of two signals. The first is an explicit `Skill` tool call whose `skill`
parameter matches `skill_name` (a namespace prefix like `plugin:skill` is removed, so
`skill_name: uipath-agents` matches `Skill(skill="uipath-coded-agents:uipath-agents")`). The
second, for an agent with no `Skill` tool, is a command that reads the skill's files (a
parameter contains `skills/<skill_name>/`). A call whose result is `permission_denied` does not
engage: the permission check refused it, so it read no skill file.
The rule reads the call's result status, not what the call did. A shell command that reads the
skill and then exits non-zero engages: Claude Code, Pi and Grok Build record it as a failed
(`error`) call, and OpenCode records it as `success`. What the command printed does not make it a
refusal, and a file read that the operating system refuses is `error`. Pi and OpenCode read a
failed call as `permission_denied` only when its text is the CLI's own refusal. Grok Build reads a
failed call as `permission_denied` when its text holds `permission policy`. Claude Code's refusals
have no fixed text, so Claude Code reads the words of a failed call whose text does not start with
a shell exit code or a file error (a failed MCP tool call, for example): when that text holds a
refusal word, such as `permission` or `denied`, the call is `permission_denied`. A call with any
other result, or with no result, engages.
The live verdict and the final grade use the same rule.

The observed label is `"yes"` when a signal is found, else `"no"`. The expected label is `"yes"`
when `expected_skill == skill_name`. **Binary scoring:** `1.0` when observed matches expected,
else `0.0`.

```yaml
- type: "skill_triggered"
  description: "uipath-agents activation"
  skill_name: uipath-agents          # the skill to detect (Skill call or file read)
  expected_skill: "${row.expected_skill}"   # the row's true skill; "" for negatives
  suite_thresholds:
    recall.yes: 0.70
    precision.yes: 0.80
```

**It needs an agent run.** It reads the trajectory, so it works only against a real agent run,
not a static check.

**The skill must be offered.** When the task sets `agent.plugins`, Coder Eval stages the skills
that those paths offer (a plugin root or a bare skills directory) and records their names (the
`SKILL.md` frontmatter `name`) in `plan.json`. A `skill_name` that is not among them fails
`coder-eval plan` before you pay for the run: the positive control cannot run. A `skill_name`
from a dataset row is checked on each expanded row. This applies also when the skill reaches the
agent in another way (for example a template's `.claude/skills/`): with `agent.plugins` set, put
the skill under test in a plugin path. A plugin path that offers no skill also fails `plan`.

**Classification metrics.** On a [dataset-backed task](#dataset), the suite aggregate has the
accuracy, the precision, the recall, the F1 and the confusion matrix across all rows. Gate the
suite with `suite_thresholds` on any metric key of the
[User Guide](USER_GUIDE.md#suite-thresholds--classification-metrics) (here the labels are `yes` and
`no`). The run exits non-zero if a listed metric is below its minimum.

**Typical pattern.** Label each dataset row with its true skill (`expected_skill`, `""` for
negatives), and add one `skill_triggered` criterion per skill against the same dataset. Each
gets its own confusion matrix from the same agent traces. This goes naturally with a skill A/B
experiment (skill plugin on against off). See the
[A/B Experiment Guide](AB_EXPERIMENTS.md#recipe-ab-a-skill).

### `system_one_judge`

The `system_one_judge` criterion is not available in this version. A task that uses it fails
at `coder-eval plan`, and the message names `llm_judge` and `agent_judge`. To grade with a
rubric, use [`llm_judge`](#llm_judge) or [`agent_judge`](#agent_judge). To grade with an outside
service, a plugin package registers its own criterion type under another name, as `uipath_eval`
does, and the package, not the task, sets the service address and the key
variable (see [Extending Coder Eval](EXTENDING.md#2-criterion-types)).

## Checker Context

`checker_context` carries the task's config for the grading side, in namespaces with reserved
keys. The only namespace is **`api_route`**. The fields are in the
[`ApiRouteContext` reference](TASK_REFERENCE.md#apiroutecontext).

```yaml
success_criteria:
  - type: llm_judge
    description: "Fix is correct"
    prompt: "Grade the fix for correctness."

checker_context:
  api_route:
    route: bedrock    # which backend the eval side uses
    model: claude-haiku-4-5   # model override for that route
```

- `route` selects the backend that `llm_judge` and `agent_judge` call. All the judge criteria
  of one task share one resolved route. The route is **separate from the agent's own route**:
  a Claude agent can be graded by a judge on a different backend. The simulator does not use
  it. It is a backend *name* (`direct`, `bedrock` or `litellm`). For `direct` and `bedrock`,
  the credentials always come from the environment (`ANTHROPIC_API_KEY` for `direct`,
  `AWS_BEARER_TOKEN_BEDROCK` and `AWS_REGION` for `bedrock`), never from the task. A backend
  that is not configured, or an unknown name, fails at `plan`.
- `model` overrides the model that the resolved route uses for **`llm_judge`**, when the
  criterion does not set its own `model:`. The order is: the criterion's own `model:`, then
  `checker_context.api_route.model`, then the built-in default. The fallback is never the
  agent's own model, so a judge without a pinned model grades the same way whatever model the
  agent uses. The `agent_judge` model comes from the criterion's own `agent:` block, and the
  simulator's from `simulation.model`.
- `route: litellm` calls the model through the `litellm` library (the `[litellm]` extra). A
  gateway model rarely speaks the Anthropic Messages API, so `model` can carry its own provider
  prefix (e.g. `azure/gpt-5.6-luna`). `model` is required for `route: litellm`. There is no
  fallback to the agent's `LITELLM_BASE_URL` or `LITELLM_AUTH_TOKEN`: `params` and `env_params`
  configure the call.

```yaml
checker_context:
  api_route:
    route: litellm
    model: azure/gpt-5.6-luna
    params:                       # arbitrary literal passthrough kwargs to litellm.acompletion
      api_version: "2024-05-01"
    env_params:                   # param name -> ENV VAR NAME (never the secret itself)
      api_base: LITELLM_BASE_URL
      api_key: LITELLM_AUTH_TOKEN
```

`params` goes directly into the `litellm.acompletion(**kwargs)` call, and litellm validates the
names. `env_params` maps a kwarg name to the *name* of an environment variable, and the value is
read just before the call. So no secret is ever written in a task or experiment YAML.
`env_params` is applied after `params`, so it wins for the same key. For an Azure deployment,
pin `api_version` in `params` to the version that the agent side uses (e.g. Codex's
`CODEX_API_VERSION`): the judge cannot inherit it.

`checker_context` merges per namespace across the packaged default experiment →
`experiment.defaults.checker_context` → `task.checker_context` → `variant.checker_context`. So a
judge-model A/B, or a judge-backend A/B, is a change to the variant, not to every task YAML.
`-D` cannot set it.

## Reference Solutions

A reference solution is always a **directory**, relative to the task YAML's own directory:

```yaml
reference:
  directory: "reference"
```

The field is in the [`ReferenceSource` reference](TASK_REFERENCE.md#referencesource). There is
no inline `code:` or single-file `file:` form. A one-file reference is a directory with one
file. `reference_comparison` names the file to compare with `reference_file`. `plan` refuses a
`reference_file` that is missing, unreadable, empty, outside the directory or not Python.

### The agent never sees it

The grading material (the reference, `task.yaml`, the criteria, the dataset row) is **not in
the agent's environment while the agent runs**. The task directory never enters an environment:
the grade gets only the declared reference. Under `driver: docker`, the material is copied
into the container after the agent's process tree is reaped and swept, and the criteria then
run. A copy, not a mount: a write to it reaches nothing. The reference is never copied into
`artifacts/`, so an archived or shared [run directory](GLOSSARY.md#run-directory) carries no solution.

For a suite that runs an agent nobody vouches for, set `sandbox.docker.grade_isolation: fresh`.
The grade then runs in a new container from a snapshot, so no process that the agent left can be
running when the material arrives.

Under `driver: tempdir` there is **no boundary**, and the record says so. The reference is staged
in a private directory outside the workspace, and its digest is verified after the run. **Use
`driver: docker` for any suite where the reference must be unreachable.** See
[Docker Isolation](DOCKER_ISOLATION.md).

### Addressing reference files

Criteria reach into the reference with the `$REFERENCE_DIR` token, in a `run_command`
command, a `json_check` `json_schema` and a judge's `files`. A `uipath_eval` `eval_set` that names
a file is a path relative to the reference. `plan` refuses a task that reads `$TASK_DIR`, and
`evaluate` refuses a stored plan whose task reads it; move the file into the reference.

Only `reference.directory` is staged. A script under `$REFERENCE_DIR` must import from inside
that directory, or the task must set `reference.directory` to the common parent of the script
and what it imports. `plan` and `run` warn about a criterion script that puts a directory above
the reference on `sys.path`.

```yaml
reference:
  directory: "reference"

success_criteria:
  # Attach one specific asset to a judge prompt
  - type: "llm_judge"
    description: "Graded against the published rubric"
    prompt: "Grade the solution against the rubric."
    include_reference: false          # don't inline the whole tree...
    files:
      - "solution.py"                 # sandbox-relative (the agent's work)
      - "$REFERENCE_DIR/rubric.md"    # ...just this one reference asset

  # Or compare against a single reference file
  - type: "reference_comparison"
    description: "Structure matches the reference"
    agent_file: "solution.py"
    reference_file: "solution.py"
```

`run_command` criteria get the same directory as the `REFERENCE_DIR` environment variable, so
`diff -r "$REFERENCE_DIR" out/` works. In the shell and the hooks of an `agent_judge` with
`include_reference`, the variable names a copy that holds only the text files that are not empty. A
criterion that uses `$REFERENCE_DIR` in a task without a `reference:` block fails at load. For an
`agent_judge`, that check reads `files`. `plan` checks the `agent:` block (its hooks and tool rules), and
nothing checks `prompt`. These checks read `$REFERENCE_DIR` and `${REFERENCE_DIR}`, and no other shell form,
such as `${REFERENCE_DIR:-ref}`.

## Pre-Run Commands

Run shell commands in the sandbox **after the setup and before the agent starts**. Use them to
seed databases, start background services or prepare the environment. The fields are in the
[`PreRunCommand` reference](TASK_REFERENCE.md#preruncommand).

By default (`fail_on_error: true`), a non-zero exit code, a timeout or an exception **stops the
evaluation** as `BUILD_FAILED`: the agent must not run against a broken environment. Set
`fail_on_error: false` on a command for an optional or informational step.

```yaml
pre_run:
  - command: "python seed_db.py"
    timeout: 30
    # fail_on_error defaults to true — if seeding fails, abort

  - command: "start-mock-server.sh &"
    # shell exits 0 immediately; background daemon keeps running

  - command: "python check_connectivity.py"
    fail_on_error: false    # warn but don't abort if connectivity check fails
```

The commands run in sequence, in the sandbox directory, with stdin on `/dev/null`: a command
that reads stdin gets end-of-file at once. They see no copy of the task directory, and no
`mock_path_dirs` entry or `record_cli` shim on PATH. The results
are recorded in
`execution.json` as `pre_run`. When a command with `fail_on_error: true` fails, the remaining
commands are skipped.

**Execution order:**

1. Sandbox setup (template sources applied, venv and node packages installed)
2. **Pre-run commands** ← here
3. The agent's turns
4. Post-run commands (if configured)
5. The success criteria

**Experiment-level defaults:**

Set `defaults.pre_run` in an experiment YAML to prepare the environment before every task. The
experiment defaults are **prepended** before the task's own `pre_run` (the experiment's setup first):

```yaml
defaults:
  pre_run:
    - command: "docker-compose up -d"
      timeout: 60
```

## Post-Run Commands

Run shell commands in the sandbox after the agent ends. Post-run commands are **informational
only**: they never change the pass/fail status, and a failure never fails the row. Use them for
artifact generation, data extraction, validation reports or cleanup. The fields are in the
[`PostRunCommand` reference](TASK_REFERENCE.md#postruncommand).

```yaml
post_run:
  - command: "python3 validate_flow.py output.flow 12 4"
    timeout: 60

  - command: "cat results.json | jq '.summary'"

  - command: "tar czf /tmp/artifacts.tar.gz ."
    timeout: 120
```

The commands run in sequence, in the sandbox directory. The results are recorded in
`execution.json` as `post_run`.

**`post_run` runs after the in-run grade**, once the grading material is removed, and before
the workspace is preserved. The criteria see the agent's work, and the preserved `artifacts/`
sees what `post_run` left, so a cleanup command does not change that grade. When the in-run grade
wrote no grade (a judge outage, an `ungraded_exit_code`), a later grade sees what `post_run` left.
Under `execute` no grade runs, so `post_run` runs at the end of the agent phase, and a later
detached grade of that row sees what `post_run` left. A detached grade of a stored run (`evaluate <run_dir>`,
`run --resume`) does not run it again. `evaluate <task> <dir> --copy` grades the copy, then runs
`post_run` there. `evaluate <task> <dir> --in-place` does not run it: the directory is yours. A
failed `post_run` command is logged and never fails the row.

**Experiment-level defaults:**

Set `defaults.post_run` in an experiment YAML to run extraction after every task. The
experiment defaults are **appended** after the task's own `post_run` (the task's work first,
then the defaults):

```yaml
defaults:
  post_run:
    - command: "cat results.json | jq '.summary'"
```

The shipped `experiments/*.yaml` declare no `post_run`. After a recorded grade, `preserve` drops the dependency and cache trees (`node_modules`, `.venv`,
`.npm-prefix` and the others), and keeps the root trees that the framework built for the task (the root `.venv` for
`sandbox.python`, the root `node_modules` for `sandbox.node`).

## Simulation (Multi-Turn User Dialog)

An optional `simulation` block. When it is present and enabled, the task runs as a dialog
between the coding agent and a simulated user (a second model with a persona and a goal),
instead of one single-shot turn. Use it for tasks where the real use is conversational:
clarifying questions, incremental requirements, corrections during the task.

> The fields, with their defaults, are in the
> [`SimulationConfig` reference](TASK_REFERENCE.md#simulationconfig). For when to use dialog
> mode, how to design a persona and a goal, trials and variance, grading, and cost, see
> **[Dialog Mode](DIALOG_MODE.md)**.

```yaml
simulation:
  enabled: true                        # Master switch; when false, simulation is skipped entirely.

  # Persona and goal (required unless `turns` scripts the user; see below).
  persona: |
    A non-technical business analyst who knows the outcome they want
    but not how automation works. Mildly impatient.
  goal: |
    Build a flow that reads invoice PDFs from an Outlook folder,
    extracts vendor/amount/date, and posts to Google Sheets.
    Do NOT volunteer the Google Sheets requirement unless asked.
  constraints:                         # Optional behavioral rules.
    - "Do not paste code — you cannot read code."
    - "If the agent goes silent for two turns, ask 'are you still there?'."

  # Termination.
  max_turns: 12                        # Hard cap on user↔agent exchanges (at most 500).
  max_reply_tokens: 1024               # Output tokens for one message, beside the thinking (1 to 16384).
  # effort: low                        # low | medium | high | xhigh | max; only for a model with adaptive thinking.
  stop_token: "<<<END>>>"              # Simulator emits this when it judges the task complete.
  stop_on_criteria_pass: true          # End early when all success criteria pass.
  max_total_tokens: 150000             # Budget across the whole dialog (default 2000000; null removes it).

  # Sampling (variance analysis).
  n_trials: 3                          # Run N independent dialogs per (task, variant).

  # Who plays the simulated user. Pinned, NOT inherited from the run's route.
  model: anthropic.claude-sonnet-4-6

  # Criteria timing.
  check_criteria: every_turn           # One of: end_of_dialog | every_turn | both.
                                       # Must be 'every_turn' or 'both' when
                                       # stop_on_criteria_pass is true.
```

**Semantics:**

- The task's `initial_prompt` is the user's *opening* message. The simulator continues from
  turn 2.
- `max_turns` is the cap in one dialog. Use `n_trials` for variance sampling.
- The `reference` solution never reaches the simulator.
- When `n_trials > 1`, each trial is its own replicate, with its own directory
  (`runs/<ts>/<variant_id>/<task_id>/<NN>/`) and its own records, like experiment `repeats`.
  `n_trials` wins over `repeats` when simulation is enabled.
- A variant can override any simulation field (persona, goal, constraints, `n_trials`, …) with
  a partial `simulation:` block, which is merged onto the task's block.

**Scripted turns.** Set `turns` instead of `persona` and `goal` to send a fixed list of user
messages, in order, in one session. No model plays the user:

```yaml
simulation:
  enabled: true
  turns:                               # turns[0] is the first prompt; set no initial_prompt.
    - "What does the knowledge base say about onboarding?"
    - "And about reimbursements?"
```

The dialog ends after the last turn. `persona`, `goal`, `constraints`, `model`, `max_turns`,
`max_reply_tokens`, `effort`, `stop_token`, `stop_on_criteria_pass` and `check_criteria` must keep their
defaults, and an
`initial_prompt` or a `prompt_mutations` layer is refused. A variant changes the script by
replacing `simulation.turns`. See [Dialog Mode → Scripted dialogs](DIALOG_MODE.md#scripted-dialogs).

**Grading simulated dialogs.** When a task uses `simulation:`, set `include_dialog: true` on
every `llm_judge` or `agent_judge` criterion. Without it, the judge sees only the agent's side,
and it can mark a premise that the user stated, and that the agent accepted, as a
hallucination by the agent.

## Command Telemetry

Coder Eval records every agent tool call. No configuration is needed.

Each tool call is a step in `trajectory.json` ([ATIF](GLOSSARY.md#atif)), with:

- the tool name (canonical and native) and its parameters,
- the status (success, error, permission denied or unknown),
- the start, the end and the duration,
- the order within the turn.

The token usage is recorded per step and per turn, for cost analysis. `run.md` has a Command
Telemetry section with the calls per tool, the performance and the slowest commands. The fields
are in the [record format](RECORD_FORMAT.md#trajectoryjson).

## Complete Example

A task that uses most features:

```yaml
task_id: "calculator_agent"
description: "Create a calculator agent using LangGraph"

initial_prompt: |
  Create a calculator agent using StateGraph that performs
  basic arithmetic operations (+, -, *, /).

agent:
  type: "claude-code"
  permission_mode: "acceptEdits"
  allowed_tools: ["Read", "Write", "Bash"]

sandbox:
  driver: "tempdir"
  python:
    env_packages:
      - pytest
      - pylint>=3.0
  template_sources:
    - type: "template_dir"
      path: "../templates/python-starter"

success_criteria:
  - type: "file_exists"
    path: "main.py"
    description: "main.py must exist"
    weight: 0.5

  - type: "file_contains"
    path: "main.py"
    includes: ["StateGraph", "BaseModel"]
    description: "Must use required libraries"
    weight: 2.0

  - type: "run_command"
    command: "python -m py_compile main.py"
    timeout: 10
    description: "Valid Python syntax"

  - type: "reference_comparison"
    agent_file: "main.py"
    reference_file: "main.py"
    comparison_method: "ast"
    pass_threshold: 0.7              # minimum similarity to pass
    description: "Code structure matches reference"
    weight: 2.5

  - type: "command_executed"
    tool_name: "Bash"
    command_pattern: "python.*main\\.py"
    min_count: 1
    description: "Agent must run the script"

reference:
  directory: "reference"    # ./reference/main.py holds the solution
```
