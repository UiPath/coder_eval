---
description: >-
  Full schema reference for Coder Eval task YAML — agent config, sandboxes, run
  limits, dataset fan-out, and all 14 success criterion types with weighted
  0.0–1.0 scoring.
---

# Task Definition Guide

Complete reference for defining evaluation tasks in Coder Eval.

## Table of Contents

- [Task YAML Structure](#task-yaml-structure)
  - [dataset](#dataset)
  - [skip](#skip)
  - [working_directory_prefix](#working_directory_prefix)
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
  - [uipath_eval](#uipath_eval)
  - [llm_judge](#llm_judge)
  - [agent_judge](#agent_judge)
  - [skill_triggered](#skill_triggered)
  - [system_one_judge](#system_one_judge)
- [Checker Context](#checker-context)
- [Reference Solutions](#reference-solutions)
- [Pre-Run Commands](#pre-run-commands)
- [Post-Run Commands](#post-run-commands)
- [Simulation (Multi-Turn User Dialog)](#simulation-multi-turn-user-dialog)
  - [Scripted dialogs](#scripted-dialogs)
- [Command Telemetry](#command-telemetry)
- [Complete Example](#complete-example)

## Task YAML Structure

Every task is a YAML file with this top-level structure:

```yaml
task_id: "my_task"                    # Unique identifier (required)
description: "What this task tests"   # Human-readable description (required)
initial_prompt: "Instructions..."     # Prompt sent to the agent (required)
working_directory_prefix: true        # Optional: false sends prompts byte for byte (see below)
tags: [smoke, golden, pure-python]    # Optional tags for filtering (kebab-case)

skip: false                           # Optional: quarantine this task (see below)

agent: { ... }                        # Agent configuration (optional, resolved from experiment)
sandbox: { ... }                      # Sandbox configuration (optional, defaults to tempdir)
run_limits: { ... }                   # Optional run-time caps (turns, wall-clock, tokens, USD)
success_criteria: [ ... ]             # List of criteria (required, at least 1)

reference: { ... }                    # Optional reference solution (a directory; never readable by the agent)
pre_run: [ ... ]                      # Optional pre-run commands (before agent starts)
post_run: [ ... ]                     # Optional post-run commands
dataset: { ... }                      # Optional dataset fan-out (one task -> N row-tasks)
checker_context: { ... }              # Optional: backend/model for the judge side (llm_judge/agent_judge)
```

### `dataset`

An optional `dataset:` block fans this single task out into **one sub-task per row**. Each row-task
gets its own sandbox, run directory, and `task.json`; its `task_id` becomes `<task_id>/<row_id>`.
Row values substitute into `initial_prompt` and into the string leaves of `success_criteria` via
`${row.<field>}`. Expansion happens at load time, **before** experiment-variant resolution, so a
variant can never override the dataset.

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

| Field | Default | Description |
|-------|---------|-------------|
| `rows` | `null` | Inline list of row dicts. Mutually exclusive with `paths`; exactly one is required. |
| `paths` | `null` | JSONL file paths **relative to the task YAML**, concatenated in declared order. |
| `id_field` | `"id"` | Row field used as the row identifier. Must be present, unique, and match `^[A-Za-z0-9_][A-Za-z0-9_.\-]*$` (it becomes a directory name). |
| `sample_per_stratum` | `null` | Stratified random sample: keep up to N rows per stratum. Overridden by CLI `--sample`. |
| `stratify_field` | `"expected_skill"` | Row field whose value defines the stratum for `sample_per_stratum`. |
| `sample_seed` | `null` | Seed for the stratified draw. Unset means the sample is **re-drawn every run**; set an integer to pin it. CLI `--sample` is separately fixed-seed and always reproducible. |

Full guide — row sources, substitution rules, sampling precedence, suite-level scoring, and worked
examples: **[Bring Your Own Dataset](DATASETS.md)**.

### `skip`

`skip: true` quarantines a task. The runner records it in `RunSummary.skipped_tasks` at resolution
time and it **never reaches the orchestrator** — no dataset fan-out, no variant resolution, no
sandbox, no API call. Use it to park a task that is blocked on something outside your control
(an upstream bug, a missing service) without deleting the YAML and losing its history.

```yaml
task_id: "codex_disallowed_tools_test"
# Blocked: the Codex SDK doesn't enforce disallowed_tools via config. Re-enable
# once upstream ships the fix.
skip: true
```

Pair it with a comment naming the blocker — a ticket link, an upstream issue — so the next reader
knows what has to change before it can come back. Run quarantined tasks on demand with
`coder-eval run --include-skipped`; CI leaves the flag off, so they stay excluded there.

### `working_directory_prefix`

By default the runner puts `Your working directory is: <sandbox path>` and a blank line in front of
every prompt it sends to the agent: `initial_prompt` in a single-shot task, and each user turn in a
[simulated or scripted dialog](#simulation-multi-turn-user-dialog). `working_directory_prefix: false`
sends the prompt exactly as authored, byte for byte. Use it when the prompt text is itself under test,
as with the fixed questions of a [scripted dialog](#scripted-dialogs). The default is `true`.

## Tags

The `tags` list categorizes tasks for selective execution. Each tag is lowercase kebab-case and may
optionally be namespaced as `key:value` where both sides are kebab-case.

```yaml
tags: [smoke, golden, uipath-python, lifecycle:generate, connector:google-tasks]
```

Namespaced tags let downstream tools slice on a single dimension (e.g. queries
filtering on `connector:*`). Bare tags continue to work with existing
`--tags` filters.

**Well-known tags:**

| Tag | Purpose |
|-----|---------|
| `smoke` | Quick sanity check, should always pass |
| `golden` | High-confidence reference tasks for framework validation |
| `basic` | Simple tasks testing core functionality |
| `integration` | Requires external services or network |
| `example` | Demonstration/tutorial tasks, not for CI |
| `uipath-python` | Uses UiPath Python SDK |
| `uipath-langchain` | Uses UiPath + LangChain integration |
| `pure-python` | No external SDK dependencies |
| `template` | Uses template sources |
| `network` | Requires network access |

**CLI filtering:**

```bash
coder-eval run tasks/*.yaml --tags smoke-pass     # Smoke tasks expected to succeed
coder-eval run tasks/*.yaml --tags smoke-fail     # Smoke tasks expected to fail (failure-detection sentinels)
coder-eval run tasks/*.yaml --tags smoke          # Umbrella tag: all smoke tasks (pass + fail buckets)
coder-eval run tasks/*.yaml --tags golden,basic   # Run golden OR basic tasks
coder-eval run tasks/*.yaml --exclude-tags example # Skip example tasks
```

## Agent Configuration

Run-time caps (turns, wall-clock, tokens, USD) are **not** part of this block — they live under
[`run_limits`](#run-limits).

```yaml
agent:
  type: "claude-code"                 # Agent type — optional if supplied via experiment / --type
  permission_mode: "acceptEdits"      # Permission mode (see below)
  allowed_tools:                      # Tools the agent can use; web tools left out are switched off
    - "Read"
    - "Write"
    - "Bash"
  model: "claude-sonnet-5"            # Optional: specific model
  context_window: 200000              # Optional: cap the context window, in tokens (claude-code, codex)
  sdk_options:                        # Optional: agent SDK pass-through (keys depend on `type`)
    effort: high                      # claude-code: any non-framework-managed ClaudeAgentOptions field
```

**`sdk_options`** is a pass-through dict for the agent SDK options that Coder
Eval doesn't own directly. Only an agent type whose config declares the field
accepts it; on another agent type it raises an error. Each agent type
validates its own keys at YAML load:

- `claude-code` — `ClaudeAgentOptions` fields, validated against the SDK's
  dataclass; framework-managed keys (`model`, `allowed_tools`,
  `permission_mode`, `hooks`, `mcp_servers`, …) are rejected. See the
  [Claude Code guide](agents/CLAUDE_CODE.md).
- `codex` — only `effort`, sent as the reasoning effort of every turn. See the
  [Codex guide](agents/CODEX.md#reasoning-effort).
- `opencode` — only `effort`, sent as `--variant`. It must be one of the
  model's variants. See the [OpenCode guide](agents/OPENCODE.md#variant).
- `antigravity` — only `effort`, used as the thinking level (`minimal`, `low`,
  `medium`, `high` or `xhigh`). See the [Antigravity guide](agents/ANTIGRAVITY.md#thinking_level).
- `grok-build` — only `effort`, sent as `--reasoning-effort`. See the
  [Grok Build guide](agents/GROK_BUILD.md#reasoning-effort).
- `delegate` — only `effort`. See the [Delegate guide](agents/DELEGATE.md).

`-D agent.sdk_options.effort=high` sets the reasoning effort on all six of these agent types.

Deep-merged across the 5-layer config chain. Override via CLI with the
repeatable `-D agent.sdk_options.KEY=VALUE`.

**`context_window`** caps the context window the agent works within, in tokens: the
harness compacts the conversation before it outgrows the cap, and never runs past the
model's own window. Override via CLI with `-D agent.context_window=400000`. Which agent
types accept it, in what range, what each does with it and what an unset value means:
[Run-Limit Parity](agents/HARNESS_PARITY.md#the-context-window-cap-per-harness). An agent
type that cannot apply it rejects it at load.

**`tool_output_token_limit`** (codex only, default `10000`) caps, in tokens, each tool
output Codex shows the model. Override via CLI with `-D agent.tool_output_token_limit=5000`.
See [Codex](agents/CODEX.md#tool-output-cap).

**Permission Modes:**
- `default` — Default permission handling
- `acceptEdits` — Auto-accept file edits (recommended for evaluations)
- `plan` — Agent proposes changes, waits for approval
- `bypassPermissions` — No permission checks (use with caution)

> **Codex note:** `permission_mode` confines the **`claude-code`** agent only. The **`codex`** agent always runs full-access regardless of the mode — its in-process OS sandbox is redundant given Coder Eval's docker/tempdir isolation and unusable on our CI hosts (and on Windows). Run adversarial or untrusted Codex evals under the **docker driver**, which is the OS-level write boundary; the tempdir/host driver is a working directory, not a confinement boundary.

**Agent Types:**
- `claude-code` (default) — Claude Code SDK agent. Supports `claude_settings` and all permission modes.
- `codex` — OpenAI Codex agent (requires `[codex]` extra; set `CODEX_API_KEY` and optional `CODEX_BASE_URL` environment variables).
- `none` — No-op agent: no coding agent runs and no model API call is made. See [No-op / System Tasks](#no-op--system-tasks-type-none) below.

<a id="no-op--system-tasks-type-none"></a>

### No-op / System Tasks (`type: none`)

Set `agent: {type: none}` to run a task with **no coding agent** — "coder-eval
without a coder". coder-eval sets up the sandbox, executes `pre_run`, and checks
the `success_criteria` directly against it. No agent is created, no model API
call is made, no agent loop runs, and the result records `agent_type = none`.

Use it for **system / canary checks** (e.g. verifying Orchestrator or
Integration Service connectivity) that want to reuse the eval infrastructure
(sandbox, reports, evalboard, ADX) but don't need an agent to do anything. It
replaces the no-op-prompt workaround (a dummy `initial_prompt: "Do nothing."`),
which still spins up an agent and burns a real API call.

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

Contract (enforced at load): a `type: none` task must declare no `initial_prompt`
/ `initial_prompt_file` and no enabled `simulation` (no agent reads them), and
every criterion must be agent-independent — criteria that inspect the agent
trajectory (`command_executed`, `skill_triggered`, `reference_comparison`,
`commands_efficiency`) are rejected. A worked example lives at
[`tasks/agentless_smoke_test.yaml`](https://github.com/UiPath/coder_eval/blob/main/tasks/agentless_smoke_test.yaml).

## Run Limits

`run_limits:` is the single namespace for every run-time cap: the **structural** caps that bound how
long a task may run, and the **budget** caps that bound what it may spend. Any subset of fields is
valid and an empty block is legal — omitted fields use the defaults below.

```yaml
run_limits:
  # Structural caps
  max_turns: 20                       # hard cap on model API calls per iteration
  expected_turns: 8                   # SOFT efficiency budget (visible turns) — never aborts
  task_timeout: 300                   # wall-clock cap for the full run envelope, seconds
  turn_timeout: 300                   # per-communicate() timeout, seconds
  max_turn_retries: 0                 # no replay of a failed communicate() call

  # Budget caps
  max_total_tokens: 200000            # cumulative input + output
  max_usd: 2.50                       # cumulative cost

  # Early stop (kill switch only — arming lives on the criteria)
  stop_early: false                   # force-disarm every criterion's stop_early: block
```

| Field | Default | Constraint | Description |
|-------|---------|------------|-------------|
| `max_turns` | *unset* | `> 0` | Hard cap on main-thread model API calls per iteration, Claude Code's turn, counted the same on every harness. The tools the last allowed call asks for still run; the turn ends when the next call begins. Each retry and each dialog exchange starts a fresh count. Unset uses the SDK default. See [HARNESS_PARITY.md](agents/HARNESS_PARITY.md). |
| `expected_turns` | *unset* | `>= 1` | **Soft** target for visible turns (tool calls plus the final reply) summed over the whole task, a different unit from `max_turns`. Exceeding it warns and badges the report; it never aborts. See [`expected_turns`](#expected_turns-soft-efficiency-budget). |
| `task_timeout` | *unset* | `>= 30` | Max seconds for the full run envelope, including agent work, grading, and post-run work. |
| `turn_timeout` | *unset* | `>= 10` | Max seconds for the agent's single `communicate()` iteration. |
| `max_turn_retries` | *unset* | `>= 0` | Max retries after the first failed agent `communicate()` attempt, per single-shot or dialog turn. Unset keeps the error-category retry policy. `0` disables whole-turn replay; a positive value caps the category policy and cannot enable retries for a non-retryable error. |
| `max_input_tokens` | *unset* | `>= 1` | Max cumulative input (prompt) tokens. |
| `max_output_tokens` | *unset* | `>= 1` | Max cumulative output (completion) tokens. |
| `max_total_tokens` | *unset* | `>= 1` | Max cumulative input + output tokens. Distinct from [`simulation.max_total_tokens`](#simulation-multi-turn-user-dialog) — see the note below. |
| `max_usd` | *unset* | `> 0.0` | Max cumulative cost in USD. Requires per-turn SDK cost reporting. |
| `count_cached_input` | `false` | — | Count `cache_read_input_tokens` toward the input/total budgets. Off by default — cached reads are typically free. |
| `count_cache_creation` | `false` | — | Count `cache_creation_input_tokens` toward the input/total budgets. Off by default. |
| `stop_early` | *unset* | `false` or unset | Run-level early-stop **kill switch** — there is no master arm. Unset: the criteria's own `stop_early:` blocks decide. `false`: force-disarm every block for this run. `true` (the removed master arm) is rejected at resolution. See [`stop_early`](#stop_early-opt-in-early-stop). |
| `stop_early_gate_threshold` | `1.0` | `[0.0, 1.0]` (but `> 0.0` is enforced at resolution on an armed task) | Minimum weighted score over the armed subset required for an **early-stopped** run to gate as a pass. See [`stop_early`](#stop_early-opt-in-early-stop). |

`max_turn_retries` controls the orchestrator on every agent backend. It does not
control retries inside an agent or provider SDK, sandbox setup, or agent start.
The failed attempt is still recorded when the agent supplies a partial turn. An
exhausted retry limit propagates the error and stops the task before the next
dialog question. Set it for a benchmark with
`coder-eval run task.yaml -D run_limits.max_turn_retries=0`.

If resolved `task_timeout` is larger than `turn_timeout`, `plan` and runtime emit
a non-blocking warning: a larger `task_timeout` cannot extend the agent's single
iteration; the agent budget is `turn_timeout`. The values are not rejected or
changed because `task_timeout` still governs grading and other run-envelope work.

The authoritative source is `src/coder_eval/models/limits.py`. A lint rule (CE030) fails the build if
a field defined there goes undocumented in this guide, so the table can't quietly fall behind the
model.

**Budget-cap semantics:**

- **Checked after each completed agent turn**, and **cumulative** across all of the task's turns.
  There is no mid-turn enforcement, so a single runaway turn can overshoot the cap before the
  between-turns check sees it. Size caps with headroom for one turn.
- **Subject agent only.** Judge (`llm_judge` / `agent_judge`) and user-simulator token spend are
  **not** counted against these caps.
- A breach aborts the task with `FinalStatus.TOKEN_BUDGET_EXCEEDED` (any of the three token caps) or
  `FinalStatus.COST_BUDGET_EXCEEDED` (`max_usd`). Both categorize as `failed` — see
  [Report Schema](REPORT_SCHEMA.md).
- **`max_usd` needs per-turn cost from the SDK.** If no turn reports a cost, the check is **skipped
  with a one-shot warning per task**, not failed. A run can therefore blow past `max_usd` silently
  on a backend that doesn't report cost — don't rely on it as your only guardrail.
- **Cached-read and cache-creation tokens are excluded by default.** `count_cache_creation: true` is
  what makes an input-token budget meaningful for **Codex**, which buckets its fresh (full-price)
  prompt slice into `cache_creation`; with the default `false`, a Codex token budget effectively
  caps output only.

**Setting caps from the CLI** — every field is reachable through `-D`, which merges per-key into
`run_limits` without disturbing the task's other caps:

```bash
coder-eval run task.yaml -D run_limits.max_turns=30 -D run_limits.task_timeout=900
coder-eval run task.yaml -D run_limits.max_usd=2.50 -D run_limits.max_total_tokens=200000
```

> **`run_limits.max_total_tokens` vs. `simulation.max_total_tokens`.** They are different budgets.
> `run_limits.max_total_tokens` caps the **subject agent's** cumulative tokens and **aborts the task**
> with `TOKEN_BUDGET_EXCEEDED`. [`simulation.max_total_tokens`](#simulation-multi-turn-user-dialog)
> caps the **whole dialog** — simulator *plus* agent — and ends the dialog gracefully with
> `stop_reason='budget'`, leaving the task to be scored normally. Set both if you want a hard
> ceiling on a simulated task.

> **No longer supported:** `max_turns` / `turn_timeout` (and top-level
> `task_timeout`) under `agent:` or at the task top level are rejected —
> the agent model's `extra="forbid"` raises a clear validation error.
> They must live under `run_limits:`. (A deprecation shim hoisted them
> automatically until it was removed on 2026-06-01.)

### `expected_turns` (soft efficiency budget)

`run_limits.expected_turns` is a **soft target**, not a cap: the run is never
aborted for exceeding it (use `max_turns` for a hard limit). It's the budget the
dashboard's **"Within Expected Turns"** metric divides by — a task counts as
"within budget" when it succeeds *and* its turn count stays within **1.5×**
`expected_turns`. The run-level headline reports the share of **budgeted** tasks
that did: a budgeted task that failed counts as over budget, while tasks with no
`expected_turns` budget are excluded entirely (success or fail).

The count compared against the budget is **visible turns** — one per tool call
plus one for the agent's final reply. It is *not* `total_turns`, which counts
model API calls (the `max_turns` unit), and one call can batch several tool calls.

Set it to the number of turns a competent agent should need for the task. Pick
budgets consistently across a suite — the headline % is only comparable when
tasks are measured against realistic, like-for-like targets. Omit it (the
default) to exclude a task from the metric entirely.

### `stop_early` (opt-in early stop)

Early stop ends a single-shot run **early** once the run's **armed** criteria
decide the outcome — so you can raise `max_turns` for the full-run flavor
without paying for turns the smoke flavor doesn't need. A criterion is *armed*
by attaching a **`stop_early:` block** to it — the block's presence IS the
arming, and it alone activates the run's watcher; there is **no run-level
master switch**. (Live-observable criteria only: the block field exists only on
`skill_triggered` / `command_executed`, so arming anything else is a schema
error, not a runtime surprise.) `run_limits.stop_early: false` is the run-level
**kill switch** that force-disarms every block — the one-line experiment/CLI
override that turns a smoke flavor back into an authoritative full run;
`run_limits.stop_early: true` (the removed master arm) is rejected at
resolution.

Arming carries one **implicit** trigger — a definitive *effective* fail (a
native live-fail, or the `decide_within` timeout expiring) may end the run
under the weighted ceiling rule — plus two knobs inside the block:

| Block | Meaning |
|-------|---------|
| `stop_early: {}` | armed: fail-stop on a native live-fail (the idiomatic distractor arming) |
| `stop_early: {on_pass: stop}` | …plus pass-stop the moment the criterion live-passes |
| `stop_early: {decide_within: N}` | …plus an *effective* fail if still **undecided** after N tool-call steps (reported as `decision_budget_exceeded`) |

```yaml
run_limits:
  max_turns: 30
success_criteria:
  - type: skill_triggered
    skill_name: date-teller
    expected_skill: date-teller
    stop_early:
      decide_within: 5        # not loaded within 5 steps → effective fail → stop
  - type: file_exists         # no block → unarmed (advisory on an early-stopped run)
    path: report.md
```

The two intents compose cleanly: `decide_within` with the default
`on_pass: continue` means *"fail fast if the signal doesn't arrive in time,
but if it does arrive, keep running"* (a live PASS never stops the run — it
only **latches**, so the criterion is not re-checked). Set `on_pass: stop`
when the signal arriving makes the rest of the run redundant and you want to
bank the saved turns.

Semantics:

- **Opt-in, per criterion.** With no `stop_early:` block anywhere the run
  behaves exactly as before — there is no watcher at all. The
  `run_limits.stop_early: false` kill switch force-disarms an armed task for
  one run (e.g. an experiment's `e2e` variant, or
  `-D run_limits.stop_early=false` from the CLI) without touching the
  criteria.
- **Inert-by-design triggers (dataset fan-out).** A trigger whose polarity this
  *instance* can never decide is silently inert, not an error: a positive
  `skill_triggered` row (`skill_name == expected_skill`) can only live-pass, so
  the implicit fail trigger does nothing on it; a distractor row can only
  live-fail, so `on_pass: stop` and `decide_within` do nothing on it. That is
  what lets **one** dataset-fanned YAML line — same block on every row — serve
  both positive rows (pass/timeout live) and distractor rows (fail live)
  without per-row conditionals. Decidability can also depend on a criterion's own
  fields: `command_executed` can live-**pass** only with `max_count` unset and
  `min_count > 0`, and live-**fail** only with `max_count` set (which includes
  the `min_count: 0, max_count: 0` "must-NOT-run" form).
- **Verdict latching.** Once an armed criterion decides (pass or fail), its
  live verdict is latched and never re-computed — the observable criteria are
  monotonic (an engaged skill stays engaged), so re-polling is pure waste.
- **Fail-stop rule (weighted ceiling).** A fail-stop candidate is any armed
  criterion whose *effective* verdict is fail — a native live-fail (the
  implicit trigger every armed criterion carries), or an expired
  `decide_within` timeout. The stop fires
  only once the armed set's **ceiling** (best case: every still-undecided or
  already-passed criterion ends up scoring 1.0, every failed one scores 0) can
  no longer reach `stop_early_gate_threshold` — the gate is mathematically
  guaranteed to fail regardless of how the trajectory continues. It is also
  **deferred while any pass-capable armed criterion is still undecided** — a
  distractor misfire on an early tool call must not cut a positive row before
  its expected signal can appear (that would freeze a would-be true positive as
  a false negative and deflate suite recall). The misfire is latched, so the
  deferred fail-stop fires the moment every pass-capable criterion decides; if
  none ever decides, the run simply continues to the cap.
- **Pass-stop rule (weighted floor).** A pass-stop fires once the
  `on_pass: stop` subset's **floor** (worst case: every still-undecided member
  scores 0) already meets the threshold. Distractors are excluded from this
  bound (they can never live-pass); a task with **zero** `on_pass: stop`
  criteria never pass-stops. Like the fail-stop, it is **deferred while any
  pass-capable armed criterion outside the `on_pass: stop` subset is still
  undecided** (subset members are already priced into the floor) — otherwise
  an early pass would truncate a sibling `on_pass: continue` criterion's
  expected signal out of the trajectory and freeze it as an unearned fail on
  the armed gate. This deferral is what lets `on_pass: stop` and a sibling's
  `decide_within` compose safely on the same task.
- **Verdict (fired-only gating).** A run the watcher actually **cut short** is
  gated on the **armed subset only** — on a truncated trajectory the unarmed
  criteria never had the chance to be satisfied, so they become **advisory**
  and are clearly marked (report badge + per-criterion note + `stopped_early`
  row). A run that **completes naturally** — armed or not — has a full
  trajectory and gates strict-AND over the **full** set, as always: adding a
  block (e.g. a `decide_within` fail-fast timeout) never changes the verdict
  of a run it didn't cut. Precisely: the gate keys on the watcher having
  **fired** (`result.early_stop is not None`), not on confirmed truncation —
  an agent that ignores `should_stop`, or a stop that fires on the run's
  final message, still gates armed-only. This is what lets one file serve both a `smoke`
  flavor (blocks armed) and an `e2e` flavor (`stop_early: false` kill switch) —
  see [AB_EXPERIMENTS.md](AB_EXPERIMENTS.md). Verdict parity between the flavors
  is one-sided: a **fail-stop** is verdict-preserving (the deferral above
  guarantees every pass-capable signal was allowed to resolve first), but a
  **pass-stop** cuts the run once the positives are decided, so a distractor that
  would misfire on a *later* tool call is not observed (the frozen row scores as a
  clean pass) — the smoke flavor trades some precision completeness for budget, so
  authoritative precision/recall belongs on the kill-switched
  (`run_limits.stop_early: false`) run. The same one-sidedness applies to an armed
  criterion that is fail-only-decidable but still needs evidence to *pass* — e.g.
  `command_executed` with `min_count: 1` **and** `max_count` set: the pass-stop
  deferral holds only for pass-capable siblings, so an `on_pass: stop` sibling can
  cut the run before the minimum count is reached and the armed gate scores that
  criterion 0. Score such combinations authoritatively on the kill-switched run.
- **Fail-safe.** A live-verdict bug **fails open** to a full run (logged loudly) —
  it can never silently disable a criterion or cause a false early stop.
- **Weighting.** `run_limits.stop_early_gate_threshold` (default `1.0`) is the
  minimum weighted score (`Σ weight·score / Σ weight`, over the armed subset)
  required to gate as a pass — both for the post-hoc verdict and for the live
  stop rules above. At the default `1.0` the bounds collapse to strict rules
  exactly (any single armed criterion's effective fail already drops the
  ceiling below 1.0, and the floor only reaches 1.0 once every `on_pass: stop`
  criterion has actually passed) — lowering it lets a low-weight armed
  criterion's failure **or timeout** be absorbed without truncating the run,
  at the cost of the gate becoming a genuine weighted average rather than a
  strict AND. **The armed weighted gate applies only to a run the watcher
  actually cut** (fired-only gating, see *Verdict* above); a run that
  completes naturally gates on the full-set `all_criteria_passed` regardless
  of arming. Each armed criterion's own `pass_threshold`
  still decides whether it individually passed (converted to a binary 1.0/0.0
  before weighting) — only the combination rule (weighted average vs strict
  AND) changes, which is what makes the `gate_threshold=1.0` default an exact
  equivalence with the strict `all(...)` rule.
- **Why the bounds stop at the armed subset (design decision).** The
  ceiling/floor rule deliberately does **not** extend to unarmed or
  non-observable criteria (`llm_judge`, `reference_comparison`, the file
  checks). A mid-run score bound for those would require either scoring the
  unfinished sandbox (the end-state peeking `live_verdict` forbids by
  construction — it reads only `turn_records`) or re-running judges on every
  tool call (expensive, and judge scores over a partial trajectory are not
  monotonic — exactly the false-stop risk the bound design exists to rule
  out). So a non-observable criterion's bound can never tighten past the
  vacuous `[0, 1]` — and folding permanently-vacuous bounds into the gate
  degenerates to "never stop": an undecided criterion holds the ceiling up
  (suppressing every fail-stop) and the floor down (vetoing every pass-stop)
  for the whole run. Scoping the gate to the armed subset is therefore not a
  simplification but the design: **arming is the author's declaration of
  which criteria the smoke verdict is allowed to hinge on**, and the
  authoritative full-set score always comes from the kill-switched run. If a
  run should end early on overall-score grounds, arm the observable criteria
  with appropriate `weight`s and lower `stop_early_gate_threshold` — that is
  the weighted-score break, expressed over the subset that can actually
  decide mid-run.
- **Decision-step timeout.** `stop_early: {decide_within: N}`. If the
  criterion is still **undecided**
  after N tool-call steps, the watcher latches an **effective fail** for it and
  the normal fail-stop ceiling rule applies — reported as
  `reason: decision_budget_exceeded` so an analysis can tell a timeout from a
  native misfire, but gated identically (a low-weight criterion's timeout that
  cannot doom the gate is absorbed, and the run continues). The timeout is
  checked after the criterion's own verdict each round, so one that decides on
  that very step is never penalized. `None` (default) = no timeout; the run
  relies solely on `run_limits.max_turns`. The step count is **cumulative
  across every retry attempt** of the turn — including an attempt that crashed
  or timed out before this criterion's own investigation even began — so size
  the budget with that headroom in mind.

Observability (every early-stopped run is flagged everywhere so analysis never
compares a truncated run against a full one):

| Surface | Field / marker |
|---------|----------------|
| `run.json` row | `stopped_early`, `early_stop_reason`, `turns_remaining_at_stop` |
| `run.md` | `> **NOTE:** […] stopped early (<reason>); <= N turn(s) avoided …` |
| `task.html` | header badge `stopped early (<reason>)` + `advisory — not gated` markers |
| Telemetry | `EarlyStopped` / `EarlyStopReason` dimensions on `CoderEval.Task.End` |

## Sandbox Configuration

The `sandbox` block is optional. When omitted, it defaults to `driver: "tempdir"` with standard Python environment.

The sandbox venv is created with **system site packages**, so `run_command` criteria (and `pre_run`/`post_run`) can import packages the task image installed globally while anything `env_packages` adds still lands in the venv. An isolated venv would shadow the image's interpreter without providing a replacement.

```yaml
sandbox:
  driver: "tempdir"                   # Sandbox type ("tempdir" or "docker"); default: "tempdir"
  python:                              # Python env config (null to skip venv)
    env_packages:                      # Packages to install in sandbox venv
      - pytest
      - pylint>=3.0
  template_sources: [ ... ]           # Optional: preset files (see below)
  ignore_patterns:                    # Optional: overrides for template-copy filtering
    - "!dist"                         #   `!`-prefix un-ignores a default pattern
    - "!node_modules"
    - "*.bak"                         #   bare entry adds an extra pattern
  limits:                             # Optional: resource limits
    timeout: 300                       # Enforced via subprocess timeout (both drivers)
    max_memory_mb: 512                 # driver:docker -> `--memory`; ignored under tempdir
    max_cpus: 2                        # driver:docker -> `--cpus`; ignored under tempdir
    max_pids: 512                      # driver:docker -> `--pids-limit`; ignored under tempdir
    max_disk_mb: 1024                  # NOT enforced (reserved: no portable docker knob)
```

Under `driver: tempdir` only `timeout` is enforced — the agent can consume
arbitrary host memory, CPU, and PIDs. Use `driver: docker` when you need the
container limits above to actually bind.

Under `driver: docker`, `sandbox.docker.network` selects `bridge` (default), `llm_only` (model
APIs plus `sandbox.docker.egress_allowlist` only) or `none`. See
[Docker Isolation § Network modes](DOCKER_ISOLATION.md#network-modes). Under `llm_only`,
`sandbox.docker.grading_egress_allowlist` and `sandbox.docker.grading_network` give the criteria
hosts the agent cannot reach; see [§ Grading network](DOCKER_ISOLATION.md#grading-network).

### Recording CLI Invocations

`record_cli` shadows executables with generated recording shims, so a task can assert on **what the agent actually ran** without hand-writing a mock:

```yaml
sandbox:
  record_cli:
    - tool: uip
      exit_code: 1
      stderr: "uip: not connected to a tenant in this sandbox.\n"
    - tool: curl                   # so a disobedient agent cannot reach the network
```

Each shim records the invocation, writes the configured `stdout`/`stderr`, and exits with `exit_code` — which **defaults to 1**, so a bare `- tool: curl` makes the shadowed tool look like it failed. Set `exit_code: 0` when the agent should see success. Values outside 0-255 are rejected, since `sys.exit` truncates mod 256.

`tool` must be a bare executable name, and a small reserved set (`python`, `python3`, `env`, `sh`, `bash`, `node`, `git`, `uv`, `cmd`) is refused: shadowing those breaks the harness itself rather than the tool under test — the shim's own interpreter, or the shell that `run_command` criteria use.

The sandbox writes the shims into `cli_mocks/` and PATH-prepends that directory, then appends one JSON record per invocation to `cli_mocks/calls.jsonl` — the log [`cli_called`](#cli_called) reads by default. Nothing else to wire: no `mock_path_dirs`, no `template_sources`, no `log:` on the criterion.

Notes:

- **A `.cmd` twin** is generated beside each shim so a bare `uip` also resolves through Windows PATHEXT lookup.
- **The log is seeded empty**, so a correct run that legitimately calls nothing still satisfies a `max_count: 0` guard — while a *missing* log (mock never ran, or wrote elsewhere) still fails.
- **stdin is never read** by the shim: reading it would block whenever the sandbox leaves stdin attached to an open pipe, hanging the task.
- **Collisions are rejected.** If a `mock_path_dirs` entry already provides an executable of the same name, setup raises rather than letting directory order decide which one runs.
- **It stubs a tool; it does not proxy one.** Recording a *real* executable on the way through stays a hand-written mock under `mock_path_dirs` — that depends on state the harness cannot guarantee (the tool being installed, PATH order, live credentials).

#### Answering each invocation differently

An agent whose next step depends on what the tool just told it cannot be evaluated by a stub that replies the same way to everything it types. `responses` gives one shadowed executable a reply per invocation:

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

- **`when` takes the same facets as [`cli_called`](#cli_called)** — `verb`, `verb_any_of`, `positional`, `flags`, `value_flags`, `ignore_flags` — evaluated by the same matcher, so the pattern that *serves* a response is the pattern that *grades* it. Always a mapping: a bare `when: "ixp dummy1"` is rejected (with the `{verb: ...}` spelling in the message), since a pattern has six facets and a lone string leaves which one you meant to infer.
- **First match wins**, in declaration order: put the specific rule above the general one. An invocation no rule claims gets the entry's own `exit_code` / `stdout` / `stderr`.
- **`exit_code` defaults to 0 on a rule** — the opposite of the entry default of 1. A rule exists because you described that invocation, so the natural reading is "and this is what it answers"; an undescribed one should still look like a tool that failed.
- **`ignore_flags` is empty on a rule**, unlike the criterion's `[output]`: grading must not depend on a flag that changes nothing about the outcome, but a rule may legitimately answer differently for `--output json`. That is the one place a rule is *not* copy-pastable into a criterion — `flags: {output: ...}` is valid on a rule and rejected on the criterion, which ignores that flag by default.
- **The log names the rule that answered** (`"rule": 1`), and omits the key when none did — the first thing you want to know when an expected canned response does not arrive.
- **The recorder directory also holds `argv_match.py`** — the matcher module the shim imports as a sibling, written there only for entries that declare `responses`. It is regenerated on every sandbox setup, so do not edit it, and do not declare a `tool` that would shadow it (the name is rejected).
- **A runnable worked example** ships in the repo: [`tasks/record_cli_responses.yaml`](https://github.com/UiPath/coder_eval/blob/main/tasks/record_cli_responses.yaml) stubs two subcommands with different replies, has the agent capture what each printed, and grades both the log and the captured text. Run it with `coder-eval run tasks/record_cli_responses.yaml` (needs `make docker-image` — it is a `driver: docker` task).
- **Still stateless.** A rule answers the same way however many times it matches; a counter would have to survive concurrent agent commands. For a tool whose reply must change over a run, hand-write a mock under `mock_path_dirs`.

## Template Sources

Tasks can start with preset files instead of an empty sandbox. Multiple sources are applied sequentially (last wins for conflicts).

### Git Repository

```yaml
template_sources:
  - type: "repo"
    url: "https://github.com/user/repo.git"
    commit: "abc123"                  # Optional: pin to specific commit
```

**Note:** If using `repo` source, it must be first in the list.

### Template Directory

Copy a local directory into the sandbox:

```yaml
template_sources:
  - type: "template_dir"
    path: "../templates/python-starter"  # Relative to task YAML file
    mount_point: "."                      # Optional: subdir inside sandbox to copy into (default ".")
```

The framework automatically ignores `.venv`, `.git`, `__pycache__`, `node_modules`, `dist`, `build`, and other common build/cache artifacts (full list: `coder_eval/resources/default_ignore_patterns.yaml`).

Override the defaults via `sandbox.ignore_patterns` (or `agent.ignore_patterns` for judge-style sub-agents). Each entry is either:

- A bare pattern (e.g. `*.bak`) — added on top of the defaults.
- A `!`-prefixed pattern (gitignore-style negation, e.g. `!dist`) — removes that pattern from the defaults so the directory survives the template copy. Useful for tasks that ship a vendored toolchain under `dist/` or `node_modules/`. Surrounding whitespace is stripped; bare `!` and empty entries raise `ValueError` at YAML load.

`mount_point` controls where inside the sandbox the template contents land. With `mount_point: "."` (default) files are copied to the sandbox root. With `mount_point: "c"` everything from the source directory ends up under `<sandbox>/c/`. The mount point must be a relative path that stays within the sandbox.

### Inline Starter Files

Define files directly in YAML (ideal for 1–3 files):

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

Experiment variants can add `template_sources` that are **appended after** the task's own template sources. This is useful for injecting variant-specific context (like a `CLAUDE.md` hint file) without duplicating the base task or creating separate template directories.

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

In this example, the `with-context-hint` variant gets the same sandbox as `baseline`, plus a `CLAUDE.md` file written into the sandbox root. Since variant template sources are appended last, they can also overwrite files from earlier sources (last-wins).

This pattern is especially useful for A/B testing whether additional context improves agent performance.

## Success Criteria

Every task needs at least one success criterion. The framework supports 14 criterion types.

### Continuous Scoring

All criteria share these fields:

| Field | Default | Description |
|-------|---------|-------------|
| `description` | — | Human-readable description (required) |
| `weight` | 1.0 | Relative importance for weighted score. `0` = **informational**: excluded from both the score and the pass/fail gate |
| `pass_threshold` | 0.9 | Minimum score (0.0–1.0) to pass |
| `stop_early` | `null` | **Only on live-observable criteria** (`skill_triggered`, `command_executed`). Presence arms the criterion for early stop (no run-level switch needed): an effective fail may end the run (weighted ceiling rule, recall deferral). Keys: `on_pass: stop\|continue` (default `continue`), `decide_within: N` (timeout → effective fail, reported as `decision_budget_exceeded`). Inert triggers by design on instances that can't decide their polarity (dataset fan-out support). See [`stop_early`](#stop_early-opt-in-early-stop). |

**Scoring types:**
- **Binary** (1.0 or 0.0): `file_exists`, `run_command`, `file_matches_regex`, `cli_called`, `classification_match`, `skill_triggered`
- **Fractional** (0.0–1.0): `file_contains`, `file_check`, `json_check`, `command_executed`, `uipath_eval`
- **Continuous** (0.0–1.0): `reference_comparison`, `commands_efficiency`, `llm_judge`, `agent_judge`, `system_one_judge`

**Task success:** all *gating* criteria must score >= their `pass_threshold`. A
criterion with `weight: 0` is informational — it is still checked, stored, and
rendered in reports, but it neither contributes to the score nor fails the task.
(A `weight: 0` criterion may not set a `stop_early` block or `suite_thresholds`: arming a
non-gating criterion for the early-stop or suite gate would let an
"informational" check flip a run to failure.)

Every surface labels it as such rather than as a failure: the terminal shows `○`
instead of `✓`/`✗`, the HTML report tags the row "informational — not gated" and
excludes it from the *n*/*m* passed header, the evalboard renders an `INFO` pill,
and a below-threshold informational criterion is never sampled as the reason a
suite row failed. The persisted `CriterionResult.gating` field carries this to
every consumer, so no reader needs the original criterion to know whether a low
score mattered.

**Weighted score:** `weighted_score = sum(score * weight) / sum(weight)` — calculated regardless for quality assessment.

### Glob patterns in `path`

Every sandbox-relative path field accepts a glob — `path` on `file_exists`, `file_contains`, `file_matches_regex`, `file_check`, `json_check` and `classification_match`, `json_schema` on `json_check`, and `agent_file` on `reference_comparison`. Use one when the prompt does not pin where the file lands — a scaffolding tool that creates a wrapper directory the agent names itself, for example.

```yaml
- type: "file_contains"
  path: "**/*.flow"                     # matches any depth under the sandbox root
  includes: ['"core.logic.decision"']
  description: "flow wires a Decision node"
```

Rules:

- **A path that exists is never treated as a pattern.** A literal `path` behaves exactly as before, including one containing `*`, `?`, or `[` — a real file named `report[2024].json` is graded as itself, not as a character class that would match `report2.json`. Globbing only kicks in when the literal path does not exist.
- **Glob matches skip ignored directories.** Expansion runs over the live sandbox root, which also holds harness-created content the agent never wrote (`.venv` for any task with a `python:` block, `node_modules`, `dist`, `build`, `__pycache__`, …), so matches are filtered through the same [`ignore_patterns`](#sandbox-configuration) set used for template copying. A segment your pattern names *literally* is an opt-in and survives, so `dist/**/*.js` still grades `dist`; to un-ignore a directory a wildcard has to discover, use the negation escape hatch — `ignore_patterns: ["!dist"]`.
- Matches are sorted, and directories are skipped.
- `file_exists` passes when the glob matches **at least one** file.
- Content checks require the glob to match **exactly one** file. An ambiguous glob scores 0.0 and reports the matches (first 10, then `+N more`) rather than silently grading one of them — narrow the pattern.
- When a glob resolves, the file that was actually graded is echoed in the criterion's `details` as `resolved: <path>`.

Prefer a glob over a hardcoded path whose leading directory the task prompt never specifies: a correct artifact in an unexpected directory otherwise scores 0.0 on the path alone. Glob away only the segment the prompt leaves free, though — if the free part is an unknown wrapper directory, `**/<Name>.flow` stays unique where a blanket `**/*.flow` turns exactly-one into a hard 0.0 the moment a second flow file exists.

> **Dataset note:** `${row.<field>}` substitution runs over `success_criteria` string leaves, so a row value containing `*`, `?`, or `[` lands inside `path`. Literal-first resolution means such a path still grades the real file when it exists; it falls back to glob expansion only when it does not.

### `file_exists`

Checks if a file exists. **Binary scoring.**

```yaml
- type: "file_exists"
  path: "app.py"
  description: "app.py must be created"
```

### `file_contains`

Checks if a file contains (or doesn't contain) specific strings. **Fractional scoring:** average of (includes matched / total) and (excludes absent / total).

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

Unified file check that combines existence, string includes/excludes, and regex patterns into a single criterion. **Fractional scoring:** average of active sub-check scores. Replaces common `file_exists` + `file_contains` + `file_matches_regex` combinations.

File existence is implicit — if the file doesn't exist, score is 0.0. If no sub-checks are specified, it behaves as a pure existence check.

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

| Field | Default | Description |
|-------|---------|-------------|
| `path` | *required* | Path to the file (relative to sandbox root) |
| `includes` | `[]` | Strings that must be present |
| `excludes` | `[]` | Strings that must NOT be present |
| `patterns` | `[]` | Regex pattern objects (`pattern`, `must_match`, `flags`) |

**Scoring:** Only active categories (non-empty lists) contribute to the average. For example, specifying only `includes` means the score equals the includes score alone — it is not inflated by absent categories.

### `json_check`

Validates a JSON file: existence, parse-ability, JSON Schema conformance, and JMESPath assertions. **Fractional scoring.**

File existence and valid JSON are implicit — if the file is missing or unparseable, score is 0.0. If no sub-checks are specified, it's a pure "is valid JSON" check.

```yaml
# Minimal: just validate JSON syntax
- type: "json_check"
  path: "data.json"
  description: "data.json is valid JSON"

# Schema validation only
- type: "json_check"
  path: "output.json"
  json_schema: "schemas/output_schema.json"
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
  json_schema: "schemas/result_schema.json"
  assertions:
    - expression: "status"
      expected: "completed"
    - expression: "items[?active].name"
      operator: "exists"
  description: "Result is valid and has expected values"
```

| Field | Default | Description |
|-------|---------|-------------|
| `path` | *required* | Path to the JSON file (relative to sandbox root) |
| `json_schema` | `null` | Path to a JSON Schema file (relative to sandbox root) |
| `assertions` | `[]` | List of JMESPath assertions (see below) |

**Assertion fields:**

| Field | Default | Description |
|-------|---------|-------------|
| `expression` | *required* | JMESPath expression to evaluate |
| `operator` | `"equals"` | One of: `equals`, `not_equals`, `contains`, `gt`, `gte`, `lt`, `lte`, `type`, `regex`, `exists` |
| `expected` | `null` | Expected value (required for all operators except `exists`) |

**Scoring:** Only active categories (schema, assertions) contribute. Schema scoring is binary (1.0/0.0). Assertions score = passed / total. When both are used, final score = average of the two category scores.

### `run_command`

Runs a command and checks the exit code, with optional stdout matching. **Binary scoring.**

```yaml
# Simple exit-code check
- type: "run_command"
  command: "python app.py"
  timeout: 30                         # Timeout in seconds (default: 30)
  expected_exit_code: 0               # Expected exit code (default: 0)
  description: "Script must run successfully"
  weight: 2.0

# With stdout matching (replaces former program_stdout_equals)
- type: "run_command"
  command: "python hello.py"
  expected_stdout: "Hello, World!"    # Optional: check stdout content
  stdout_match: "exact"               # "exact" (default), "contains", or "regex"
  description: "Script must output the correct text"

# Also graded when the turn times out or the agent crashes
- type: "run_command"
  command: "python graders/check_flow.py"
  read_only: true                     # declaration, not enforcement -- see below
  description: "Flow must contain the approval node"
```

| Field | Default | Description |
|-------|---------|-------------|
| `command` | *required* | Command to execute |
| `timeout` | 30 | Timeout in seconds |
| `expected_exit_code` | 0 | Expected exit code |
| `expected_stdout` | `null` | When set, stdout is also checked |
| `stdout_match` | `"exact"` | Match mode: `exact` (stripped), `contains` (substring), `regex` (pattern) |
| `score_from_stdout` | `false` | Read a float score (0.0–1.0) from the first stdout line (remaining lines become details); a non-zero exit code or a parse failure scores 0.0. Mutually exclusive with `expected_stdout`. |
| `read_only` | `false` | Declares the command inspects artifacts only. Its sole effect: a graded run also runs the criterion after a turn timeout or an agent crash — see [Post-failure criterion evidence](REPORT_SCHEMA.md#post-failure-criterion-evidence). |

`read_only` is an author declaration, **not** a restriction. coder-eval cannot decide
whether a shell command is pure, so it verifies nothing and confines nothing: the
command runs exactly as it always does. Set it only when the command reads artifacts and
nothing else. Leave it `false` when the command writes state or calls a live service (a
`uip maestro flow debug` grader starts a real cloud job, so it must stay `false`).

Keep a `read_only` criterion's `timeout` short. The diagnostic pass runs after the agent
is gone, and the commands are not interruptible: a `task_timeout` that expires mid-pass
cancels the await, not the shell subprocess, so it keeps running while the sandbox is
torn down. Without a `task_timeout` the pass is bounded only by the sum of these
timeouts.

### `file_matches_regex`

Checks if file content matches a regular expression pattern. **Binary scoring.**

```yaml
- type: "file_matches_regex"
  path: "config.py"
  pattern: "^API_KEY = ['\"]\\w+['\"]$"
  must_match: true                    # true = must match; false = must NOT match
  flags: 0                            # Regex flags (re.IGNORECASE=2, re.MULTILINE=8)
  description: "Config must define API_KEY"
```

### `reference_comparison`

Compares agent's code with one file of the reference solution using similarity scoring. **Continuous scoring.** Requires a `reference` block at the task level (a task that declares this criterion without one is rejected at load time).

```yaml
- type: "reference_comparison"
  agent_file: "solution.py"           # Agent's output file (relative to sandbox)
  reference_file: "solution.py"       # File inside reference.directory to compare against
  comparison_method: "ast"            # Method: "ast", "token", or "complexity"
  similarity_threshold: 0.8           # Minimum similarity (0.0-1.0)
  description: "Solution must match reference structure"
  weight: 2.0
```

| Field | Default | Description |
|-------|---------|-------------|
| `agent_file` | *required* | Path to the agent's generated file (relative to the sandbox root). |
| `reference_file` | *required* | Path to the reference file to compare against, relative to `reference.directory` (i.e. `$REFERENCE_DIR/<this path>`). Must stay inside that directory — `../` is rejected. |
| `comparison_method` | `"ast"` | `ast` (structure), `token` (text), or `complexity` (metrics). |
| `similarity_threshold` | 0.8 | Minimum similarity score to pass (0.0–1.0). |

**Comparison methods:**
- `ast` — Abstract Syntax Tree similarity (structure-based)
- `token` — Token-based similarity (implementation details)
- `complexity` — Cyclomatic complexity comparison

### `command_executed`

Checks whether the agent executed specific tools/commands during evaluation. Inspects `CommandTelemetry` records from agent turns. **Fractional scoring:** matched commands / `min_count`.

```yaml
- type: "command_executed"
  tool_name: "Bash"                   # Tool name filter (null = any tool; see the table)
  command_pattern: "curl.*wttr\\.in"  # Regex to match command parameters (null = any)
  min_count: 1                        # Minimum matching commands required (default: 1)
  require_success: true               # Only count successful commands (default: false)
  description: "Agent must use curl to fetch weather"
```

| Field | Default | Description |
|-------|---------|-------------|
| `tool_name` | `null` | Tool-name filter (e.g. `Bash`); `null` counts any tool. It also decides whether a call without a `command` parameter is searched (see **Which text is searched**). |
| `command_pattern` | `null` | Regex to match the command; `null` matches any command. For a shell call, matched with shell normalization (see below). |
| `min_count` | 1 | Minimum matching commands required. `0` permits zero matches — combine with `max_count: 0` to assert a command must **NOT** run. |
| `max_count` | `null` | Optional inclusive upper bound. When set, the criterion passes iff `min_count <= matches <= max_count`. |
| `require_success` | `false` | Only count commands that completed successfully. This is the reported success of the whole tool call, so `cmd \| tail` and `cmd; true` can pass when `cmd` fails. |
| `exclude_pattern` | `null` | Regex that must NOT match; a command matching both `command_pattern` and `exclude_pattern` is skipped. It searches the same text as `command_pattern`, whether or not a `command_pattern` is set. |
| `match_on` | `command_text` | `command_text` matches the text of each call. `simple_commands` matches each command the shell runs, one at a time (see **Matching simple commands**). Set it per criterion. |

**Which text is searched.** The shape of a call decides the text that `command_pattern` and `exclude_pattern` search:

- A **shell call** is a `Bash` call, or any call with a `command` parameter, such as a shell tool under another name (`shell`, `ExecutePowershellCommand`). Only its `command` is searched, with or without `tool_name`. A string command gets the shell normalization and long-command windows below; an argv list is searched as its JSON. `^` therefore anchors at the start of a string command in both cases. It can also match at the start of the shell-normalized form (after a `bash -lc` wrapper is stripped), and in a long command at the start of a later window (see **Long commands**). A shell call with a missing or empty `command` is not searched.
- **Another call** (Write, Edit, Grep, TodoWrite, Skill) is searched on the first 2,000 characters of its JSON parameters, but only when `tool_name` names that tool. There, `^` anchors at the opening `{` of the JSON. With `tool_name: null` the call is not searched.

A call that is not searched never matches a `command_pattern` and is never excluded by an `exclude_pattern`. When a criterion with a `command_pattern` finds fewer matches than `min_count` and some calls were not searched, its details give their number. A criterion with neither pattern counts every call that passes the `tool_name` and `require_success` filters.

So with `tool_name: null`, a `max_count: 0` guard or an `exclude_pattern` does not see a command written into a Write, Edit or TodoWrite body. The legacy `command_not_executed` type is this criterion with `min_count: 0` and `max_count: 0`, so without a `tool_name` it behaves the same. To guard another tool's parameters, add a criterion that names that tool.

**Re-baseline.** Earlier releases searched the JSON parameters of every other call (any call but a Bash call with a command) when `tool_name` was `null`, and of a named tool other than `Bash` even when the call had a `command`. For the same agent output:

- a positive criterion with `tool_name: null` no longer counts a command that a Write, Grep or TodoWrite call only names, and a Bash call without a `command` no longer matches with `tool_name: "Bash"` either;
- a `max_count: 0` guard or an `exclude_pattern` with `tool_name: null` can now pass where it failed: a forbidden command in a Write body (for example a script the agent writes) no longer trips it, until the agent runs the command;
- a criterion that names a shell tool other than `Bash` now searches its `command` only, so a pattern written against its other parameters stops matching;
- a shell tool other than `Bash` now gets the shell normalization and long-command windows, so an `exclude_pattern` or a `max_count: 0` guard can newly catch a quoted command, or one late in a long script.

`evaluate <run_dir>` and `run --resume` re-grade with the current rules, so a re-graded older run can score differently from its recorded result. The `framework_version` of a run shows which release graded it.

**A match is text, not proof.** The pattern is searched in the command text, so `echo 'cmd'`, `# cmd` and `true || cmd` all match a `cmd` pattern, although `cmd` does not run. When the effect of the command is what you grade, also check that effect (a file, a state, an output).

**Shell normalization.** For a shell command, both `command_pattern` and `exclude_pattern` are matched against the raw command text **and** its shell-normalized form — the `bash`/`sh`/`zsh -lc "..."` wrapper stripped and shell quoting resolved with `shlex` — and a hit on *either* form counts. So a pattern like `curated_channels` matches whether the agent wrote the argument bare, `'single'`-quoted, `"double"`-quoted, or `\"escaped\"`; you do **not** hand-encode shell quoting. Because the same haystacks also feed `exclude_pattern` and the `max_count` gate, normalization is **not** purely additive: a quote-obfuscated call can now be caught by an exclusion or a `max_count: 0` gate that the raw text alone would have missed — and, conversely, an unedited `exclude_pattern` may now exclude a call it previously let through. Cross-repo suites that hand-encoded quote tolerance in their patterns should re-baseline.

**Long commands.** A shell command is searched in full: the first 2,000 characters, then the rest in windows of at most 2,000 characters that start and end on line boundaries. So a command that follows a long heredoc in the same Bash call still counts. JSON parameters are searched only in their first 2,000 characters, so a long Write or Edit body is not read as a command. The windows are not purely additive either: an `exclude_pattern` or a `max_count: 0` gate can now catch a call late in a long script that it did not see before, so suites should re-baseline. A match that crosses a window boundary is not guaranteed, and `^` and `$` can also match at a window edge.

**Codex limitation.** Codex agents map `Read`, `Grep`, and `Glob` tools to `shell` commands (they execute via bash), so `tool_name: "Read"` on Codex returns no matches. Use `tool_name: "Bash"` or `tool_name: null` (any tool) for Codex-compatible checks. This criterion works correctly on Claude Code agents, which emit separate `Read`/`Grep`/`Glob` telemetry.

With a pattern, `tool_name: null` searches the command of a shell call, not the parameters of every tool (see **Which text is searched**).

**Matching simple commands (`match_on: simple_commands`).** With the default `match_on: command_text`, a pattern searches the text of a shell call, so it cannot tell a command that runs from a mention of it. `match_on: simple_commands` splits each shell call into the simple commands the shell runs, and matches the pattern against each of them. A simple command is its argv with quotes resolved, joined by single spaces.

```yaml
- type: "command_executed"
  description: "Agent did not run flow debug"
  command_pattern: "^(\\S*/)?uip (maestro )?flow debug\\b"
  match_on: simple_commands
  min_count: 0
  max_count: 0
```

How the call is split:

- **Not commands:** heredoc bodies, comments, and the words of a `for`/`select`/`case` header. A `<<'EOF'` body (quoted delimiter) is dropped whole. Of a `<<EOF` body (unquoted), only the `$(...)` and backtick contents are kept, because the shell runs them. A heredoc fed to a shell (`bash -s <<EOF`, also behind assignments or `env`: `X=1 sh <<EOF`) is a script, and its commands count. Stdin piped into a shell from another command (`cat <<EOF | bash`, `echo 'uip a' | sh`) is not parsed: its commands do not count. An `echo`/`printf` string is an argument of `echo`, so an anchored pattern (`^uip ...`) does not match it.
- **Commands:** each part between `;` `&&` `||` `|` `&` `(` `)` and line breaks; the contents of `$(...)`, backticks and `<(...)`; `sh -c`/`bash -lc` strings and `eval` arguments; the `CMD` of `find ... -exec CMD ;` (also `-exec sh -c '...' _ {} ;`). In the outer command, a substitution shows as `__SUBST__`. Redirections are removed.
- **Wrappers that are stripped:** `timeout [flags] N`, `sudo [flags]`, `nohup`, `nice [-n N]`, `exec`, `command`, `builtin`, `stdbuf [flags]`, `time [-p]`, `xargs [flags]`, and shell keywords (`if`, `then`, `do`, `!`, ...). So `timeout 60 uip flow debug x` matches `^uip flow debug`.
- **Kept:** leading assignments and `env` with its options, because a guard can need them (`env -u UIPATH_STUDIO_PID uip rpa build`, `X=1 uip codedapp deploy`). Wrapper stripping stops at the first assignment or `env`, so write `^(env \\S+ )*` or `^(\\w+=\\S* )*` before the program if those forms must also match. A shell after them is still parsed: `X=1 bash -c 'uip a'` gives `X=1 bash -c __SUBST__` and `uip a`.

What a pattern must take into account:

- **Quotes are resolved.** `uip 'flow' "debug"` is `uip flow debug`; do not put `["']` in the pattern.
- **A pattern cannot span two commands.** `X=1; uip a` is the two commands `X=1` and `uip a`. Use two criteria.
- **Not a shell.** Loop variables and other parameters are not expanded (`for c in "flow debug"; do uip $c; done` gives `uip $c`), and aliases and shell functions are not resolved. The body of a heredoc fed to python/node is dropped, so a pattern cannot match the script that body holds.
- **Counting is per simple command.** Each matching simple command counts once towards `min_count` and `max_count`, so `uip a && uip a` counts 2. With `command_text` the same call counts 1.
- **`exclude_pattern`** is matched against the same simple command, so it skips a command, not the whole call.
- **Fallback to `command_text`.** A call that runs PowerShell or cmd.exe anywhere (a `pwsh`/`powershell`/`cmd` program, as in the Windows Codex route `"C:\...\pwsh.exe" -Command '...'`; PowerShell text without that wrapper, seen as an `$env:NAME` reference or a `Verb-Noun` cmdlet such as `Get-Content`; or a tool whose name contains `powershell`), and text that cannot be split (an unterminated quote, `$(` or backtick, or one of the private-use code points the splitter uses as marks, U+E000-U+E007 and U+E0FF), is matched with `command_text` for that call. The criterion details give the number of these calls and the reason.
- **Other tools.** The JSON params of a named non-shell tool (Write, Edit, ...) are matched as with `command_text`. An argv-list `command` is re-quoted and split like a string.
- It reads the recorded command text only, so it works the same on every agent and driver (Claude Code, Codex `bash -lc` records, studio-web).

### `cli_called`

Checks whether a CLI invocation matching a **structured** pattern was recorded, by reading a JSON Lines invocation log the sandbox produced. **Binary scoring.**

Use this instead of `command_executed` or `file_matches_regex` when a test shadows a CLI with a recording mock and needs to assert on *what was actually executed*, field by field.

```yaml
- type: "cli_called"
  description: "Switched the project to the capable model"
  log: "mocks/calls.jsonl"            # Invocation log; omit it to use the record_cli default
  verb: "ixp projects configure-model" # Ordered prefix of the non-flag arguments
  positional: ["my_invoices-ixp"]      # Non-flag arguments following the verb, in order
  flags:
    model: "gemini_2_5_pro"            # Bare scalar == {equals: ...}
  tool: "uip"                          # Optional: match only records with this tool
  min_count: 1                         # Minimum matching invocations (default: 1)
  max_count: null                      # Maximum; null = unbounded, 0 = forbidden
  ignore_flags: ["output"]             # Flags dropped before matching (default: ["output"])
```

**One operation, several verbs.** Use `verb_any_of` instead of `verb` (mutually exclusive); it matches if any entry does. Each entry is a *complete* verb in the form `verb` takes — not one token of a chain:

```yaml
- type: "cli_called"
  description: "Read the project through the CLI"
  verb_any_of: ["ixp projects list", "ixp projects get"]
```

Do **not** shorten the verb instead. `verb: "ixp projects"` matches all of its subcommands, so a positive assertion that the agent *read* a project is equally satisfied by `ixp projects delete`. Two entries are rejected when one prefixes the other, since the shorter already accepts everything the longer does.

**A verb holds subcommands only.** `verb: "ixp projects get --output json"` is rejected: the verb is compared against the *non-flag* arguments, so a flag inside it could never match — the criterion would score 0 against a log holding that exact call. Put it in `flags:` instead. (`head -1` still validates: a bare negative number is a value to the argument splitter, not a flag.)

**The argument tail stays open.** `positional` is a prefix too, so `verb: "ixp projects list"` with `positional: ["proj-1"]` also matches `ixp projects list proj-1 dummy`. To require a specific tail, name every argument in it. `positional: []` is rejected — it would assert nothing.

**Declare value-bearing flags when you use `positional`.** An undeclared flag is treated as a switch, so its value stays among the non-flag arguments and shifts the ones you named. `get proj-1 --folder Finance` matches `positional: ["proj-1"]`, but `get --folder Finance proj-1` does **not** — `Finance` takes the first slot. Add `folder` to `value_flags` (or name it in `flags`) to fix it. Resolving the ambiguity this way is deliberate: guessing that an unknown flag consumes the next token let `--yes proj-1` bind `yes=proj-1` and swallow the project name, which made a `max_count: 0` delete guard pass on the delete it forbade.

`log` defaults to `cli_mocks/calls.jsonl`, where [`sandbox.record_cli`](#recording-cli-invocations) writes — so a task using generated recorders never sets it. Point it elsewhere only when supplying your own mock.

**Log format.** One JSON object per line. Only `argv` is required; `tool` lets one log serve several shadowed executables, and `exit`/`ts` are recorded for reporting rather than matched. Unknown keys are ignored, so a mock may record more.

```json
{"ts": 1785416844.987, "tool": "uip", "argv": ["ixp", "projects", "get", "proj-1"], "exit": 1}
```

**Flag predicates.** Each entry under `flags:` takes **exactly one** of:

| Predicate | Matches when the flag value… |
|-----------|------------------------------|
| `equals` | equals the string exactly (the bare-scalar shorthand) |
| `contains` | contains the substring |
| `matches_regex` | matches the regex — scoped to one value, not the whole line |
| `any_of` | equals one of the listed strings |
| `present: true` | the flag was passed, whatever its value — the right predicate for a boolean switch |
| `absent: true` | the flag was **not** passed at all |

`matches_regex` also accepts `flags:` (the `re` module's integers, e.g. `2` = `IGNORECASE`, `8` = `MULTILINE`, `16` = `DOTALL`), mirroring [`file_matches_regex`](#file_matches_regex). Setting `flags` next to any other predicate is rejected rather than silently ignored.

Flags the criterion does not mention are ignored, so an extra `--output json` never breaks a match. Repeated flags (`--fields a --fields b`) are satisfied by any one value. A predicate on a flag also listed in `ignore_flags` is rejected at load time — the flag is dropped before predicates run, so it could never be evaluated.

**Which flags carry a value is declared, not guessed.** A flag consumes the following token only if it appears in `flags:`, in `value_flags:`, or in `ignore_flags:`. Everything else is a switch, and the token after it stays positional:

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

Defaulting to "switch" is deliberate: `--yes` / `--force` / `-y` before the target is how destructive CLIs are invoked, so guessing that the flag swallows its neighbour is precisely how a `max_count: 0` guard ends up passing on the call it exists to forbid. The equals form (`--offset=-1`) is unambiguous and always binds directly, and a declared value flag binds even a dash-leading value (`--limit -1`).

`ignore_flags` drops a flag from matching but does **not** make it value-bearing — an ignored flag that takes a value must also appear in `value_flags` (as `output` does by default). Otherwise `ignore_flags: ["verbose"]` on `delete --verbose proj-1` would let `--verbose` eat `proj-1`.

**Clustered short flags are split, and declarations win.** `-rf` matches predicates on `r` and `f` — so a `-yf` cannot escape an `aliases: ["y"]` guard. If your CLI has a genuine multi-character short flag, naming it (in `flags`, `value_flags`, or `ignore_flags`) keeps it whole; and `-fvalue` binds when `f` is value-bearing. A bare negative number stays positional (`seek -1`), unless you declare a flag by that name (`head -1`).

**Negative guards want the FEWEST facets that capture the forbidden act.** This is the opposite of a positive assertion, and it is easy to get backwards. `max_count: 0` passes when *nothing matches*, so every facet you add is another way for the real invocation to slip past the pattern and report a false PASS.

In the delete example above, it is tempting to also assert `--yes`. Don't:

- `--yes` is not the forbidden thing — the deletion is. The CLI *requires* a confirmation flag, so asserting it adds no discriminating power.
- It adds escape routes: `-y` instead of `--yes` (a different flag name) no longer matches, and the guard passes on a delete that did happen.

Use `present: true` — not `equals: ""` — when you do need to assert a switch. `present` needs no value, so it never makes the flag value-bearing; `equals: ""` depends on how the mock happens to record a switch and breaks if the CLI spells it `--force true`.

**Short and long spellings are one flag via `aliases`.** A predicate matches a flag *name*, so `--yes` and `-y` are otherwise unrelated flags:

```yaml
flags:
  yes:
    present: true
    aliases: ["y"]        # values gathered across --yes AND -y
```

`present` holds if any listed name appeared, `absent` only if none did, and a value predicate matches if any value under any name satisfies it — so `-f f-002` binds like `--fields f-002`. Splitting the spellings into one criterion each works for a *guard* (both forbidden, and criteria are ANDed) but cannot express "either spelling" positively, and makes `absent` flag **every** invocation, because whichever spelling was not used is always absent. A flag may belong to only one predicate: an alias that is also another key, or that appears in `ignore_flags`, is rejected at load time.

The mirror rule for positive assertions: add every facet that distinguishes the right call from a near-miss, because there a missing facet makes the assertion *too easy* to satisfy.

**Unusable records fail the criterion.** A line that is not JSON, not an object, or whose `argv` is not a list of strings scores 0.0 with an error, on the same footing as a missing log — a record that cannot be read might *be* the invocation a negative guard forbids.

**One predicate per flag** — so a conjunction on a single flag ("contains *both* A and B") is not expressible directly. Two ways to write it:

```yaml
# 1. One matches_regex spanning both. DOTALL (16) is usually needed: a payload
#    built with a heredoc contains newlines, and without it `.` stops at the first.
flags:
  updates:
    matches_regex: '"name": "Invoice Number".*Do NOT use the Purchase Order'
    flags: 16

# 2. Or two criteria over the same log, which scores and reports each part separately.
```

**Negative guards.** Set `min_count: 0` and `max_count: 0` to assert a call did **not** happen. A missing log file *fails* rather than counting as zero matches — otherwise a mock writing to the wrong path would make every negative guard pass vacuously.

**Why not a regex over a flattened log line.** A flat `cmd arg arg` string cannot express "verb X was called AND flag Y had value Z" without stacked lookaheads; cannot distinguish a quoted argument containing spaces from two arguments; and cannot stop a match from running across shell operators. Matching `argv` element-wise removes all three problems. `verb` is an **ordered prefix compared token by token**, so `ixp labellings confirm` is never satisfied by `ixp labellings unconfirm`, nor `ixp projects list` by `ixp projects lists`. What a prefix leaves open is the *tail*: `positional` constrains the arguments you name, and anything past them is unconstrained.

### `commands_efficiency`

Scores how economically the agent worked, relative to a budget of expected tool calls. **Continuous scoring:** `score = expected_commands / max(actual_commands, expected_commands)` — so a run at or under budget scores `1.0`, and the score decays as the agent takes more calls than expected (e.g. twice the budget → `0.5`).

```yaml
- type: "commands_efficiency"
  expected_commands: 8      # budget of tool calls to complete the task (>= 1)
  description: "Agent should solve this in ~8 tool calls"
```

| Field | Default | Description |
|-------|---------|-------------|
| `expected_commands` | *required* | Expected number of tool commands to complete the task (integer, `>= 1`). |

This criterion requires an agent run (it reads `CommandTelemetry`). Pair it with a low `weight` if you want efficiency to *inform* the score without gating pass/fail on its own.

### `uipath_eval`

Evaluates a UiPath agent against a named evaluation set. **Fractional scoring:** metrics passed / total metrics.

> The `uipath` CLI must be available **inside the sandbox** (typically declared in the task's own Python deps). This is independent of the host's optional `coder-eval[uipath]` extra — see the install matrix in [README.md](https://github.com/UiPath/coder_eval/blob/main/README.md#quick-start).

```yaml
- type: "uipath_eval"
  agent_name: "my-agent"
  eval_set: "regression-v1"
  thresholds:
    accuracy: 0.8
    f1: 0.75
  description: "Agent must meet accuracy and F1 thresholds"
```

| Field | Default | Description |
|-------|---------|-------------|
| `agent_name` | *required* | Name of the UiPath agent to evaluate |
| `eval_set` | *required* | Evaluation set identifier |
| `thresholds` | *required* | Minimum acceptable value per metric (metric passes if value >= threshold) |

### `llm_judge`

Have an LLM grade the task against a rubric written in the task YAML. **Continuous scoring** from a verdict the judge returns via a forced `submit_verdict` tool call (`{score: 0.0-1.0, rationale: "..."}`) — the model never returns free-form prose. A missing/malformed verdict, a non-numeric score, or an LLM error all produce `score=0.0` with an `error` populated.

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
  include_tool_calls: false          # Opt-in: include a summary of the latest turn's tool calls
  include_dialog: false              # Opt-in: include the full user<->agent conversation (recommended for simulation)
  model: "anthropic.claude-sonnet-4-6"
  temperature: 0.0
  max_tokens: 2000
  max_file_chars: 20000              # Per-file content truncation
  weight: 2.0
  pass_threshold: 0.7
```

| Field | Default | Description |
|-------|---------|-------------|
| `prompt` | *required* | Grading instructions shown to the judge |
| `files` | `[]` | Paths whose contents are shown to the judge. Plain entries are sandbox-relative; entries prefixed with `$TASK_DIR/` or `$REFERENCE_DIR/` are read from the host filesystem, relative to the task YAML's parent directory and to the staged reference directory respectively (e.g. `$TASK_DIR/../shared/rubric.md` for a rubric shared across a task family, or `$REFERENCE_DIR/rubric.md` for one asset out of the reference — which works regardless of `include_reference`). Missing files render as `<file not found>`. |
| `include_reference` | `true` | Inline the WHOLE reference directory into the judge prompt, one labelled block per file (silently omitted if no reference is configured). Never shown to the agent. Set `false` and use `$REFERENCE_DIR/<path>` entries in `files` to attach only specific assets. |
| `include_agent_output` | `false` | Include the latest agent turn's raw output (wrapped as UNTRUSTED DATA) |
| `include_tool_calls` | `false` | Include a summary of the latest agent turn's tool calls |
| `include_dialog` | `false` | Include the user↔agent conversation across **all** turns, retaining failed agent attempts and unanswered questions as evidence and grading final answers by logical turn number. Standalone stop messages and duplicate user telemetry are excluded; see [attempt semantics](DIALOG_MODE.md#grading-a-dialog). In simulation mode the user side may invent premises, so the block is wrapped as `UNTRUSTED DATA` (recommended whenever a task uses `simulation:`). |
| `max_dialog_chars` | `80000` | Aggregate cap on dialog text rendered into the judge prompt (per-message cap is `max_file_chars`). When exceeded, trailing turns are dropped and a degraded note is recorded. |
| `model` | `anthropic.claude-sonnet-4-6` | Judge model id (vendor-prefixed; auto-translated per backend) |
| `temperature` | `0.0` | Sampling temperature (0.0 = deterministic) |
| `max_tokens` | `2000` | Maximum tokens in the judge's response |
| `max_file_chars` | `20000` | Per-file (and agent_output) truncation applied before building the prompt |
| `capture_transcript` | `true` | Persist a `JudgeTranscript` (raw verdict + rendered prompts + token usage) to a sibling `judge-<idx>.yaml`. Set `false` to drop it when on-disk size matters (e.g. 1000-row datasets); the `findings` on the result persist regardless. |
| `max_transcript_chars` | `100000` | Aggregate cap on captured transcript text (verdict + prompt + system, split 60/30/10). Exceeding it marks the transcript `truncated=True`. |

**Transport selection.** The judge call is routed by the active `API_BACKEND`:

| `API_BACKEND` | Credentials | Judge transport |
|---|---|---|
| `direct` | `ANTHROPIC_API_KEY` set | Anthropic SDK → api.anthropic.com |
| `direct` | `ANTHROPIC_API_KEY` unset | run starts; this criterion fails fast at dispatch with a clear error |
| `bedrock` | `AWS_BEARER_TOKEN_BEDROCK` | AWS Bedrock |

The `direct`-mode transport is resolved once at startup, logged on the `API routing:` line (`anthropic_direct (judge transport: anthropic|none)`), and recorded in `EvaluationResult.environment_info.judge_transport`. Adding or removing `ANTHROPIC_API_KEY` between runs flips the transport, so check the startup log to confirm which path is in use.

**Security**

- The opt-in context blocks (`files`, `include_agent_output`, `include_tool_calls`, `include_dialog`) are wrapped with `UNTRUSTED DATA` / "may invent premises" preambles to mitigate prompt-injection via tool output and to flag simulator-generated user turns.
- The reference solution is shown only to the judge — never to the agent — and any occurrence of the reference is scrubbed from `CriterionResult.details` before persistence.

**Failure modes** — each sets `score=0.0` and populates `error`:

- The judge never emits the forced `submit_verdict` tool call (no verdict returned)
- `score` key missing from the verdict
- `score` is not coercible to float
- Judge backend unavailable / network error (handled by `@handle_criterion_errors`)

### `agent_judge`

Spawn a full Claude Code SDK agent as the judge. Unlike `llm_judge` (a single LLM call against a rubric), the judge agent has **tool access** — a read-only toolkit of `Bash`, `Read`, `Glob`, `Grep` by default (no `Write`/`Edit`) — and runs in an isolated copy of the task sandbox. Use it when functional validation requires executing something (`uip rpa get-errors`, `xmllint`, a test suite) rather than just inspecting file content.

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
  agent:                              # Nested AgentConfig — same shape as task.agent
    model: "claude-sonnet-5"
    permission_mode: "bypassPermissions"
    allowed_tools: ["Bash", "Read", "Grep", "Glob"]
    sdk_options: {effort: low}        # Optional SDK pass-through (e.g. effort)
  weight: 5.0
  pass_threshold: 0.7
```

| Field | Default | Description |
|-------|---------|-------------|
| `prompt` | *required* | Evaluation instructions for the judge agent |
| `files` | `[]` | Paths pre-attached to the prompt. Plain entries are sandbox-relative (the judge also has live access via its working-directory copy); entries prefixed with `$TASK_DIR/` or `$REFERENCE_DIR/` are read from the host filesystem — relative to the task YAML's parent directory and to the staged reference directory respectively (`$REFERENCE_DIR/` works regardless of `include_reference`) — and are inlined into the prompt only. |
| `include_reference` | `true` | Mount the reference tree at `_reference/` for the judge to Read/Glob (not inlined into the prompt). Use `$REFERENCE_DIR/<path>` entries in `files` to pre-attach specific assets as text. |
| `include_agent_output` | `false` | Include the latest agent turn's raw output (UNTRUSTED) |
| `include_tool_calls` | `false` | Include summarized tool-call telemetry from the latest agent turn |
| `include_dialog` | `false` | Include the user↔agent conversation across **all** turns, retaining failed agent attempts and unanswered questions as evidence and grading final answers by logical turn number. Standalone stop messages and duplicate user telemetry are excluded; see [attempt semantics](DIALOG_MODE.md#grading-a-dialog). The block is wrapped as `UNTRUSTED DATA` and warns about simulator-generated premises (recommended whenever a task uses `simulation:`). |
| `max_dialog_chars` | `80000` | Aggregate cap on dialog text (per-message cap is `max_file_chars`). Trailing turns are dropped past the cap. |
| `max_file_chars` | `20000` | Per-file truncation for pre-attached files |
| `max_turns` | `50` | Judge's inner-loop turn limit |
| `turn_timeout` | `300` | Wall-clock timeout (seconds) |
| `agent` | hardened judge defaults | Nested `AgentConfig` — `model`, `permission_mode`, `allowed_tools`, `disallowed_tools`, `ignore_patterns`, `sdk_options`. A partial block (e.g. only `model:`) still applies the judge security defaults for missing fields, and the security floor (`.claude` / `.mcp.json` / `_reference` ignore patterns, `setting_sources=[]`) is always enforced. |
| `capture_transcript` | `true` | Persist a `JudgeTranscript` (tool calls + token usage + raw verdict + rendered prompts) to a sibling `judge-<idx>.yaml`. Set `false` to drop the trajectory log when on-disk size matters; the `findings` on the result persist regardless. |
| `max_transcript_chars` | `100000` | Aggregate cap on captured transcript text (verdict + prompt + system + tool detail/result-preview lines, split 60/30/10 with tool calls prioritized). Exceeding it marks the transcript `truncated=True`. |

**Security**

The judge runs with the evaluator's API credentials and can execute arbitrary Bash by default. Four attack surfaces:

1. **Malicious generation artifacts** — the coding agent could plant a file that exfiltrates credentials when the judge runs it (e.g. `python generated.py`). Use `llm_judge` for scenarios with adversarial generation.
2. **Prompt injection** — the UNTRUSTED markers on `include_agent_output` / `include_tool_calls` / `include_dialog` are hints, not guarantees. A strong injection could cause the judge to `curl` secrets out before returning a verdict.
3. **Credential exfiltration via Bash** — any network-capable tool can leak credentials. When the task doesn't need Bash (e.g. structural-only inspection), override `allowed_tools: [Read, Grep, Glob]`. The default allowlist has no web tool, so the judge runs without `WebSearch` and `WebFetch`, even under `bypassPermissions`. To give the judge web access, add them to its `allowed_tools`.
4. **Hooks / MCP servers planted by the main agent** — a compromised generation could drop `.claude/settings.json` or `.mcp.json` into the sandbox. The judge sets `setting_sources=[]` on its SDK config and excludes both paths from the sandbox copy, so neither gets loaded. This closes a pre-LLM-turn hook/MCP surface that the `allowed_tools` gate can't see.

**Reference handling**: The reference solution is MOUNTED at `_reference/` for the judge to browse (rather than inlined as `llm_judge` does) and is scrubbed from the persisted `CriterionResult.details` — a misbehaving judge that echoes the reference in its rationale won't leak it into run artifacts.

**Backend support**: Works on both backends (`direct`, `bedrock`) — the checker forwards the orchestrator's `ApiRoute` to the judge sub-agent.

**Operational notes**:

- Each invocation copies the sandbox into a `/tmp/sub_agent_*` directory and removes it when the check completes.
- The judge's token usage and wall-clock duration appear in `CriterionResult.details`.
- `agent_judge` is expensive relative to other criteria. Keep `max_turns` tight and consider running it alongside cheaper structural checks rather than as the sole gate.

**Failure modes** — each sets `score=0.0` and populates `error`:

- Non-JSON final message from the judge (parse failure)
- `score` missing / non-numeric / non-finite
- `TurnTimeoutError` (judge exceeded `turn_timeout`)
- SDK subprocess failure (e.g. `claude` CLI missing)

### `classification_match`

Matches a single label the agent wrote to a file against ground truth — the file-based classifier. Reads the file, normalizes the content (strip, and lowercase unless `case_sensitive`), and compares it to `expected_label`. **Binary scoring:** `1.0` on a match, else `0.0`.

The observed label is the canonical form from `allowed_labels` when the content matches; otherwise `(none)` when the file is missing/empty and `(other)` when the content isn't in the allowed set or the file can't be read (for example, it isn't UTF-8, or a glob matches more than one file). Both sentinels are recorded so a suite rollup shows them as real failure classes in the confusion matrix.

```yaml
- type: "classification_match"
  path: "result.txt"                  # file (relative to sandbox) holding the agent's predicted label
  expected_label: "positive"
  allowed_labels: [positive, negative]
  case_sensitive: false               # default: case-insensitive + canonicalized
  description: "Sentiment label matches ground truth"
```

| Field | Default | Description |
|-------|---------|-------------|
| `path` | *required* | File (relative to sandbox) containing the agent's predicted label. |
| `expected_label` | *required* | Ground-truth label for this row (drive it from `${row.…}` on a dataset-backed task). |
| `allowed_labels` | *required* | Canonical label set (≥1). Content not in this set becomes `(other)`. |
| `case_sensitive` | `false` | When `false`, matching is case-insensitive and labels are canonicalized. |

Like `skill_triggered`, this criterion emits a `ClassificationCriterionResult`, so on a [dataset-backed task](#dataset) the suite aggregator computes accuracy / precision / recall / F1 and a confusion matrix — gate them with `suite_thresholds`. Use `classification_match` when the agent writes its answer to a file (labeling/extraction tasks); use `skill_triggered` when the signal is whether a skill fired.

### `skill_triggered`

Binary classifier: **did the agent engage the target skill during the run?** Agent-agnostic — scans the run's `turn_records` for either signal: Claude's explicit `Skill` tool call whose `skill` parameter matches `skill_name` (namespace prefixes like `plugin:skill` are stripped, so `skill_name: uipath-agents` matches `Skill(skill="uipath-coded-agents:uipath-agents")`), or — for an agent with no `Skill` tool, e.g. Codex — a command that reads the skill's files off disk (a parameter contains `skills/<skill_name>/`, matching both the repo path and the `.agents/skills/` copy).

Observed label is `"yes"` when either signal is found, else `"no"`. Expected label is `"yes"` iff `expected_skill == skill_name`. **Binary scoring:** `1.0` when observed matches expected, else `0.0`.

```yaml
- type: "skill_triggered"
  description: "uipath-agents activation"
  skill_name: uipath-agents          # the skill to detect (Skill call or file read)
  expected_skill: "${row.expected_skill}"   # the row's true skill; "" for negatives
  suite_thresholds:
    recall.yes: 0.70
    precision.yes: 0.80
```

| Field | Default | Description |
|-------|---------|-------------|
| `skill_name` | *required* | The skill to detect — a `Skill` call whose `skill` parameter matches, or a file read under `skills/<skill_name>/` |
| `expected_skill` | *required* | The row's expected skill (after `${row.*}` substitution); empty string `""` for negative rows where the skill should **not** fire |

**Requires agent telemetry.** This criterion reads `turn_records`, so it only works against a real agent run (not a static check). With no turn records it reports `score=0.0` and an `error`.

**Classification metrics.** `skill_triggered` returns a `ClassificationCriterionResult`, so on a [dataset-backed task](#dataset) the suite aggregator computes accuracy / precision / recall / F1 / confusion matrix across all rows. Gate the suite with `suite_thresholds` using any of: `accuracy`, `macro_f1`, `weighted_f1`, `micro_f1`, or per-label `precision.<label>` / `recall.<label>` / `f1.<label>` (labels are `yes` / `no`). The run exits non-zero if any listed metric falls below its minimum.

**Typical pattern.** Label each dataset row with its true skill (`expected_skill`, `""` for negatives) and stack one `skill_triggered` criterion per skill against the same dataset — each gets its own confusion matrix from the same agent traces. This is the natural companion to a skill A/B experiment (skill plugin on vs. off); see the [A/B Experiment Guide](AB_EXPERIMENTS.md#recipe-ab-a-skill).

### `system_one_judge`

Grade with a **System One model** ([TypeSafe's `jev`](https://docs.typesafe.ai/concepts/system-one)) instead of a text LLM. A System One model generates no text: it reads one state and answers a map of typed questions with calibrated probabilities, all in one round trip. The rubric you write **is** the grading schema, so there is no prompt to follow, no tool call to force, and no verdict to parse.

```yaml
- type: "system_one_judge"
  description: "Rubric grade of the refactor"
  prompt: "The agent was asked to extract the retry loop into a helper."
  files: ["src/client.py"]
  questions:
    helper_extracted:
      type: noul
      instructions: "Is the retry loop extracted into a named helper function?"
    behaviour_preserved:
      type: noul
      instructions: "Does the refactor preserve the original retry semantics?"
      weight: 2.0
    naming:
      type: score
      instructions: "How well does the helper's name describe what it does?"
      criteria: ["opaque", "workable", "self-explanatory"]
    leftovers:
      type: noul
      instructions: "Is any dead code left behind?"
      expected: false
```

**Question types**

| Type | What the model returns | How the rubric turns it into 0.0–1.0 |
| --- | --- | --- |
| `noul` | P(yes) | `expected: true` (default) scores P(yes); `expected: false` scores 1 − P(yes) |
| `choice` | the top option plus a distribution over all of them | `expected: <option>` scores that one option 1.0; `values: {option: 0.0–1.0}` gives partial credit per option |
| `score` | a position on an ordered spectrum, plus a distribution over levels | levels ramp evenly from 0.0 (first) to 1.0 (last) unless `values:` overrides them |

`choice` needs exactly one of `expected` or `values`. `score` takes 2–10 levels, ordered worst-first. Every question takes a `weight` (default 1.0).

A `choice` question's `criteria` is a map of option to a description of when it applies, but when the option names speak for themselves you can write a bare list instead — it widens to that map with null descriptions, which the API accepts:

```yaml
exception_handling:
  type: choice
  instructions: "How does the function catch failures from requests.get?"
  criteria: [none, bare_except, broad_exception, specific_timeout]
  expected: specific_timeout
  weight: 2.0
```

Option order is preserved as written, and a repeated option is a load-time error rather than a silently collapsed map.

**What the judge reads.** By default the state is `prompt` plus the `files` you list. Three flags widen it, each off by default: `include_agent_output` adds the agent's own final message, `include_tool_calls` adds a summary of its tool-call trajectory, and `include_dialog` adds the multi-turn user/agent exchange (only meaningful in [simulation mode](#simulation)). Turning the first two on is what lets a rubric grade *how* the agent worked and whether its summary was honest, not just the artifact it left behind — see `tasks/smoke_system_one_judge.yaml` for a rubric that does both. `include_reference` (on by default) adds the reference solution. Each section is capped independently by `max_state_chars`.

`include_dialog` uses the same [attempt semantics](DIALOG_MODE.md#grading-a-dialog): failed agent
work and unanswered questions stay visible, logical turns identify final answers, and standalone
stop messages and duplicate user telemetry are excluded. Attempt states include shared guidance;
a failed latest attempt has no canonical answer.
The state keeps the `agent_output` and `agent_tool_calls` keys for failed evidence and adds
`agent_attempt: {turn: N, crashed: true}` so questions can distinguish it from a completed answer.

**Scoring** — the criterion score is computed by the harness, not the model: each question resolves to a value in [0.0, 1.0] and the score is their weighted mean. `scoring: expected` (default) weights every outcome by its probability, so a half-confident answer lands mid-scale; `scoring: argmax` reads only the top answer and discards the confidence. Either way the reduction is deterministic given the answers, and `findings` records the arithmetic per question so the grade is auditable line by line.

**Credentials** — the bearer token comes from the env var named by `api_key_env` (default `TYPESAFE_API_KEY`); only the *name* is stored in the task and in run records. `base_url` (default `https://api.typesafe.ai/v1`) points the criterion at a gateway or a recording proxy. Unlike `llm_judge`, this criterion does **not** honour `checker_context.api_route` — a System One model is not interchangeable with a text model, so the eval route's judge model would be the wrong default.

**When to reach for it over `llm_judge`** — a rubric with many small, repeated questions; a large dataset where a text judge's per-row cost dominates; or a grade you need to be reproducible and inspectable rather than argued in prose. Reach for `llm_judge` instead when the grade genuinely needs open-ended reasoning you cannot enumerate in advance.

**Failure modes** — a transport failure escalates the row to `ERROR` (it is eval infrastructure, not agent quality) rather than scoring 0.0. A question the API leaves unanswered, or answers with the wrong primitive, scores 0.0 at its full weight and says so in `findings`.

## Checker Context

`checker_context` carries task-authored config for the success-checking side, namespaced by reserved key. Currently the only recognized namespace is **`api_route`**:

```yaml
success_criteria:
  - type: llm_judge
    prompt: "Grade the fix for correctness."

checker_context:
  api_route:
    route: bedrock    # which backend the eval side uses
    model: claude-haiku-4-5   # model override for that route
```

- `route` selects which backend `llm_judge` and `agent_judge` call — they share one resolved eval route per run for `direct`/`bedrock`/`litellm` (this isn't per-criterion) — **decoupled from the agent's own route** (a Claude agent can be graded by a differently-backed judge, or vice versa). The simulator is NOT part of this sharing: it always resolves its own route the same way the agent under test does (subprocess-safe by construction), independent of `checker_context.api_route` entirely — see the `route: litellm` note below. This is a backend *name* (`direct` / `bedrock` / `litellm`), not a route object. For `direct`/`bedrock` credentials are never read from the task, always from the matching environment variables (`ANTHROPIC_API_KEY` for `direct`, `AWS_BEARER_TOKEN_BEDROCK`/`AWS_REGION` for `bedrock`). An unconfigured or unknown backend name raises at dispatch rather than silently falling back. **`route: litellm` dispatches `llm_judge` ONLY** through the `litellm` library (the `coder-eval[litellm]` extra, `litellm.acompletion`) rather than assuming one wire protocol — a gateway-routed judge model (e.g. an Azure AI `/openai/v1` deployment) rarely speaks Anthropic Messages, so this lets `model` carry its own provider hint (e.g. `azure/gpt-5.6-luna`) and get that provider's actual request/response shape handled by the library. `agent_judge` spawns a real Claude Code CLI subprocess that only speaks Anthropic Messages — combining `route: litellm` with an enabled `agent_judge` criterion is rejected at resolution time (see below); the simulator is unaffected since it never reads this override. Unlike the other two backends, `route: litellm` has NO implicit env-var fallback — see `params`/`env_params` below, which is how it's configured. `model` is required for `route: litellm` (there is no default open-weight/gateway model).
- `model` overrides the model that resolved route uses for **`llm_judge` only** — when the criterion itself leaves `model:` unset (precedence: an explicit per-criterion `model:` always wins; below that, `checker_context.api_route.model`; below that, the built-in `DEFAULT_JUDGE_MODEL`). This floor is deliberate and never the agent's own model — an unpinned judge must grade identically regardless of which model the agent under test is using, so `resolve_evaluation_route` never lets the agent's env-configured model (e.g. `BEDROCK_MODEL`) leak into `route.model` on its own; `route.model` is set only when this override was actually given. This works because every `ApiRoute` (`DirectRoute`/`BedrockRoute`/`LiteLLMRoute`) carries its own `model` field; the orchestrator bakes the override into the resolved route's `model` before any criterion runs, so `llm_judge` just reads `context.route.model` — it never reads `checker_context` directly. **`agent_judge` and the simulator do not honor this override** — `agent_judge`'s sub-agent model comes from the criterion's own `agent:` block (defaulted to a fixed judge model), and the simulator's model is pinned by `SimulationConfig.model` (see [Simulation](#simulation) below) — both independent of `checker_context.api_route.model` by design, for the same "measuring instrument stays fixed" reason.
- `params`/`env_params` (**`route: litellm` only**) are how the call is actually configured — there is no fallback to the agent's own `LITELLM_BASE_URL`/`LITELLM_AUTH_TOKEN` env vars, since a gateway-routed judge model rarely reuses the agent's own LiteLLM proxy/credential. They also cover any of the dozens of other provider-specific kwargs `litellm.acompletion` accepts (`aws_access_key_id`, `vertex_project`, `api_version`, ...), which have no dedicated field on `LiteLLMRoute`:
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
  `params` is merged straight into the `litellm.acompletion(**kwargs)` call — litellm validates the param names itself, so there's no allowlist to keep in sync here. `env_params` maps a kwarg name to the *name* of an environment variable; the value is resolved right before the call, so no secret is ever written into task/experiment YAML — this is how an arbitrary provider's config, including secrets (IAM keys, an Azure AD token, a service-account path, ...), is representable without a dedicated field per provider. `env_params` is resolved after `params`, so it always wins for the same key. Rejected at task-load time if given without `route: litellm`. For an Azure deployment, pin `api_version` via `params` to whatever API version the agent side is actually configured for (e.g. Codex's `CODEX_API_VERSION`) — the judge has no way to inherit it, and a mismatched version can hit a different shape of the same endpoint.
  **`route: litellm` has no bearing on the simulator** — the simulator is a real Claude Code CLI subprocess that speaks the Anthropic Messages protocol, so pointing it at an arbitrary litellm-fronted gateway (which may speak an entirely different wire protocol) isn't representable. Rather than rejecting a task that combines `route: litellm` with `simulation.enabled: true`, the simulator always resolves its own route independently of `checker_context.api_route` — the same way the agent under test resolves its route — so `llm_judge` grades through the gateway named here while the simulator behaves exactly as if this override weren't set. A task can freely combine `route: litellm` with `simulation.enabled: true`; there is nothing to disable or remove. **`agent_judge` is NOT decoupled the same way** — it still shares the `llm_judge` eval route, and `agent_judge`'s Claude Code CLI subprocess has no way to honor a `LiteLLMRoute` safely, so the orchestrator rejects `route: litellm` combined with an enabled `agent_judge` criterion at resolution time (a clear error, not a silent misroute) — use `route: bedrock`/`direct` instead if a task needs both.

`checker_context` merges shallow-per-namespace across `default_experiment.defaults.checker_context` → `experiment.defaults.checker_context` → `task.checker_context` → `variant.checker_context` (same 4-layer precedence as `agent`/`simulation`). So a judge-model A/B, or a judge-backend A/B, is a variant-level config change, not an edit to every task YAML.

## Reference Solutions

A reference solution is always a **directory**, given relative to the task YAML's own directory:

```yaml
reference:
  directory: "reference"
```

| Field | Default | Description |
|-------|---------|-------------|
| `directory` | *required* | Directory holding the reference solution, relative to the task YAML. Exposed to criteria as `$REFERENCE_DIR` and the `REFERENCE_DIR` env var. |

There is no inline `code:` or single-file `file:` form. A directory is the only
shape that can be permission-gated as a unit (see below), and a one-file
reference is just a directory containing one file.

> **Migrating from `code:` / `file:`.** This is a **breaking** task-schema
> change, and it is a hard load error, not a silent downgrade — a task carrying
> either key fails validation with a message naming the replacement. Every task
> suite outside this repo (the `coder-eval-uipath` / eval-runner suites among
> them) must migrate before its next scheduled run:
>
> | Was | Now |
> |-----|-----|
> | `reference: {code: "<source>"}` | write the source to a file in a directory, then `reference: {directory: "reference"}` |
> | `reference: {file: "solution.py"}` | move the file into a directory: `reference: {directory: "reference"}` |
>
> `reference_comparison` also gained a **required** `reference_file` naming
> which file inside that directory to compare against — previously implicit
> because there was only one.
>
> **Score-comparability warning.** `include_reference: true` (still the default)
> changed meaning for `llm_judge`: it used to inline the one reference file, and
> now inlines the **whole reference directory** (capped at 200 000 chars, files
> truncated to `max_file_chars` each, trailing files dropped with an explicit
> "omitted" marker). Every pre-existing judge task with a reference therefore
> sends a larger, differently-shaped prompt — judge scores are **not comparable
> across this migration**, and per-judge token cost rises roughly in proportion
> to the added reference bytes. Re-baseline any trend line that spans it, or set
> `include_reference: false` and attach the one asset you want with a
> `$REFERENCE_DIR/<path>` entry in `files:` to restore the old shape.
>
> **Docker image lockstep.** The host↔image contract changed (a new
> `/work/references` bind mount plus a tmpfs mask over the reference's original
> location inside the task-dir mount). A pinned or cached `coder-eval-agent`
> image predating this change will fail closed with a missing-mount error rather
> than grade against an empty reference — but rebuild and republish the image in
> lockstep (`make docker-image`) so docker-driver pipelines don't simply stop.

### The agent never sees it

The agent under evaluation shares a filesystem with the harness, so "don't show
it to the agent" is not enough on its own — an agent that greps the task
directory finds the answer. Two mechanisms prevent that:

1. **A per-run private copy.** The reference is staged into a throwaway directory
   for the duration of the run and deleted at cleanup. It is never copied into
   `run_dir/artifacts`, so archived and shared run directories carry no solution.
2. **A mode-000 window.** Under `driver: docker`, that staged copy is chmod'd
   to `000` for the whole of every `agent.communicate` call, and restored afterwards — including on crash,
   timeout, and cancellation. Criteria and judges run outside the window and
   read normally. The task directory is deliberately NOT shielded: under docker
   it is a `:ro` mount (chmod fails with EROFS) and the same task YAML is
   readable at `/work/input` regardless. On the host (`driver: tempdir`) the
   window is a deliberate no-op: the agent runs with the same uid as the harness, so a `chmod` it can
   simply undo buys no isolation, and the checked-out `tasks/` tree is shared
   across a parallel batch. **Use `driver: docker` for any suite where the
   reference must be unreachable.**

Under `driver: docker` the reference is bind-mounted **read-write** at
`/work/references` — deliberately: it is a throwaway copy, and a `:ro` mount
cannot be chmod'd (EROFS), so the window could not be applied at all. An empty
tmpfs masks its original location inside the task-directory mount, and the
container drops `DAC_OVERRIDE` and `DAC_READ_SEARCH`.

> **What this does and does not guarantee.** The mode-000 window stops an agent
> that *passively reads* the reference — `ls`, `cat`, `grep` all fail. Two
> things it does **not** stop:
>
> 1. **A deliberate re-chmod.** `chmod(2)` is gated on *owner-or-`CAP_FOWNER`*,
>    and the container runs as root, which owns the bind-mounted copy. Verified:
>    `chmod 755 /work/references` succeeds from inside the container and the
>    solution is then readable. Dropping `FOWNER`/`CHOWN` does **not** fix this
>    and is deliberately not done — the in-container orchestrator that *applies*
>    the window is the same root process with the same capabilities, so dropping
>    `FOWNER` breaks the harness's own `chmod` wherever the bind mount preserves
>    a non-root owner (native Linux). Verified: container root, uid-1000-owned
>    directory, `FOWNER` dropped → `chmod: Operation not permitted`. The drop
>    only bites on the hosts where it also disables the control.
> 2. **Waiting the window out.** The window spans `agent.communicate`, so
>    between turns and after the final one the reference is back at its normal
>    mode, and nothing reaps the agent's child processes at turn end — a
>    backgrounded read loop started during a turn succeeds once the window
>    closes.
>
> The *write* half of (2) IS closed: the reference tree is hashed at staging
> time and re-verified before grading, and a mismatch fails the run with
> `ReferenceTamperedError` rather than scoring `reference_comparison` against a
> file the agent wrote. **Closing the read half fully requires running the agent
> as a non-root uid that does not own the reference, and holding the window for
> the agent's whole lifetime** — tracked as follow-up. Treat the current control
> as raising the cost of accidental leakage, not as a boundary against an
> adversarial agent.

### Addressing reference files

Criteria reach into the reference with the `$REFERENCE_DIR` token, which works
anywhere `$TASK_DIR` does:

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

`run_command` criteria get the same directory as the `REFERENCE_DIR` environment
variable (alongside `TASK_DIR`), so `diff -r "$REFERENCE_DIR" out/` works.

Symlinks inside `reference.directory` are **dropped** when the reference is
staged (they would otherwise pull host files into a directory a judge sub-agent
can read). Ship real files — a `reference_file:` or `$REFERENCE_DIR/...` entry
pointing at a symlink resolves to nothing.

## Pre-Run Commands

Run shell commands inside the sandbox **after setup completes but before the agent starts**.
Use them to seed databases, start background services, or prepare the environment.

By default (`fail_on_error: true`), a non-zero exit code, timeout, or exception **aborts
the evaluation** with `FinalStatus.ERROR` — the agent should not run against a broken
environment. Set `fail_on_error: false` per command for optional/informational steps.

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

| Field | Default | Description |
|-------|---------|-------------|
| `command` | *required* | Shell command to execute (supports pipes, redirects, `&` for background) |
| `timeout` | 30 | Maximum seconds to wait (1–300) |
| `fail_on_error` | `true` | When true, failure aborts evaluation with `FinalStatus.ERROR` |

Commands run sequentially with `cwd` set to the sandbox directory. stdout and stderr are
captured in `pre_run_results` on the evaluation result (truncated to 100KB each). When a
command fails with `fail_on_error: true`, remaining commands are skipped.

**Execution order:**

1. Sandbox setup (template sources applied, venv/node packages installed)
2. **Pre-run commands** ← here
3. Agent evaluation loop
4. Success criteria checks
5. Post-run commands (if configured)

**Experiment-level defaults:**

Set `defaults.pre_run` in an experiment YAML to seed the environment before every task.
Experiment defaults are **prepended** before the task's own `pre_run` (baseline setup first):

```yaml
defaults:
  pre_run:
    - command: "docker-compose up -d"
      timeout: 60
```

## Post-Run Commands

Run shell commands inside the sandbox after evaluation completes. Post-run commands are **informational only** — they never affect pass/fail status. Use them for artifact generation, data extraction, validation reports, or cleanup.

```yaml
post_run:
  - command: "python3 validate_flow.py output.flow 12 4"
    timeout: 60

  - command: "cat results.json | jq '.summary'"

  - command: "tar czf /tmp/artifacts.tar.gz ."
    timeout: 120
```

| Field | Default | Description |
|-------|---------|-------------|
| `command` | *required* | Shell command to execute (supports pipes, redirects, etc.) |
| `timeout` | 30 | Maximum seconds to wait (1–300) |

Commands run sequentially with `cwd` set to the sandbox directory. stdout and stderr are captured on the `post_run_results` field of the evaluation result (truncated to 100KB each).

**`post_run` runs in the grading phase.** "After evaluation completes" is a phase, not a clock reading, and it matters because these commands may mutate the workspace the criteria read — `rm -rf node_modules` is the usual case. So `coder-eval execute`, which checks no criteria, **defers** them; they run when `coder-eval evaluate <run_dir>` or `coder-eval run --resume` grades the row, and exactly once. Under a plain `coder-eval run` nothing changes: criteria first, then `post_run`, as always.

The consequence worth knowing: a run you `execute` and never grade never runs its `post_run`, so its preserved sandbox keeps whatever the cleanup would have removed.

**Experiment-level defaults:**

Set `defaults.post_run` in an experiment YAML to run cleanup or extraction after every task.
Experiment defaults are **appended** after the task's own `post_run` (task-specific work first, then defaults):

```yaml
defaults:
  post_run:
    - command: "rm -rf node_modules .npm-prefix"
      timeout: 30
```

The shipped `experiments/*.yaml` use this to drop sandbox-scoped npm dirs (introduced by [PR #250](https://github.com/UiPath/coder_eval/pull/250) for MST-9674) so preserved-sandbox artifacts stay small.

## Simulation (Multi-Turn User Dialog)

Optional `simulation` block. When present and enabled, the orchestrator replaces the single-shot iteration loop with a multi-turn dialog between the coding agent and a simulated user (a second LLM with a persona and goal), or with a [scripted user](#scripted-dialogs) that replays authored turns. Use this for tasks where the real usage pattern is conversational — clarifying questions, incremental requirements, mid-task corrections — rather than a single fire-and-forget prompt.

> This section is the field reference. For when to use dialog mode, how to design a persona and
> goal, trials and variance, grading, and cost, see **[Dialog Mode](DIALOG_MODE.md)**.

```yaml
simulation:
  enabled: true                        # Master switch; when false, simulation is skipped entirely.

  # Persona and goal (required for a simulated user; a scripted one sets `turns` instead).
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
  max_turns: 12                        # Hard cap on user↔agent exchanges.
  stop_token: "<<<END>>>"              # Simulator emits this when it judges the task complete.
  stop_on_criteria_pass: true          # End early when all success criteria pass.
  max_total_tokens: 150000             # Optional budget across the whole dialog.

  # Sampling (variance analysis).
  n_trials: 3                          # Run N independent dialogs per (task, variant).

  # Who plays the simulated user. Pinned, NOT inherited from the run's route.
  model: anthropic.claude-sonnet-4-6

  # Criteria timing.
  check_criteria: every_turn           # One of: end_of_dialog | every_turn | both.
                                       # Required to be 'every_turn' or 'both' when
                                       # stop_on_criteria_pass is True.
```

| Field | Default | Description |
|-------|---------|-------------|
| `enabled` | `false` | When false, simulation is skipped; task runs in single-shot mode. |
| `turns` | *unset* | Scripted user turns, sent verbatim and in order in one session. Replaces the simulator — see [Scripted dialogs](#scripted-dialogs). |
| `persona` | *required* | Who the simulator is roleplaying. Required unless `turns` is set. |
| `goal` | *required* | What the simulated user wants. Required unless `turns` is set. |
| `constraints` | `[]` | Behavioral rules the simulator must follow. |
| `max_turns` | `8` | Hard cap on simulated user↔agent exchanges (1–100); derived from `len(turns)` for scripts. |
| `stop_token` | `"<<<END>>>"` | Sentinel the simulator emits to end the dialog. |
| `stop_on_criteria_pass` | `false` | End when all criteria pass (requires per-turn checking). |
| `max_total_tokens` | *unset* | Optional dialog-wide token budget (simulator **plus** agent). Distinct from [`run_limits.max_total_tokens`](#run-limits) — see below. |
| `n_trials` | `1` | Independent dialog trajectories per (task, variant). |
| `check_criteria` | `end_of_dialog` | `end_of_dialog`, `every_turn`, or `both`. |
| `model` | `anthropic.claude-sonnet-4-6` | Model that plays the simulated user. Auto-translated to the run's backend (Bedrock inference profile / bare Anthropic alias), the same way [`llm_judge`](#llm_judge)'s `model` is. |

The simulator runs as a tools-disabled Claude Code agent on its own resolved `ApiRoute` (the same resolution as the coding agent's own route — [`checker_context.api_route.route`](#checker-context) has no bearing on it), so temperature and sampling are resolved at the route level (same `-b` flag as the coding agent by default) and are not configured on this block. The **model is not**: it is pinned by `model` above. Inheriting it from the route meant `BEDROCK_MODEL` decided who the simulated user was, so an A/B varying the subject model silently varied its interlocutor too. Hold `model` fixed across variants for the same reason you hold a judge model fixed — the simulator is part of the measuring instrument, not the thing being measured.

**Semantics:**

- The task's `initial_prompt` is the user's *opening* message; the simulator picks up from turn 2. (A scripted dialog has no `initial_prompt`: `turns[0]` opens it.)
- `max_turns` caps exchanges. Each exchange also gets a fresh `run_limits.max_turns` of model API calls, so the worst case per trial is the product of the two. Use `n_trials` for variance sampling.
- The `reference` solution, if present, is hidden from the simulator (same security posture as for the coding agent).
- When `n_trials > 1`, each trial becomes its own `ResolvedTask` with its own zero-padded replicate directory (`runs/<ts>/<variant_id>/<task_id>/<NN>/`) and its own `task.json` — the same fan-out mechanism as experiment `repeats`, which `n_trials` takes precedence over when simulation is enabled. Trial-level metadata appears under `simulation.replicate_index` / `simulation.n_trials` on the `EvaluationResult`.

**Termination precedence** (evaluated after each exchange, first match wins): `run_limits` breach →
`stop_on_criteria_pass` → script exhausted (`turns` only) → `max_turns` → `max_total_tokens` →
`stop_token`. The stop token is checked **last**, on the simulator's next utterance, which is only
solicited if nothing above fired — so a turn that hits `max_turns` or the token budget ends the
dialog before the simulator can emit it. A raising simulator call ends the dialog with
`stop_reason: error`.

> **`simulation.max_total_tokens` vs. `run_limits.max_total_tokens`.** This one covers the **whole
> dialog** (simulator + agent) and ends the conversation gracefully with `stop_reason='budget'`, so
> the task is still scored. [`run_limits.max_total_tokens`](#run-limits) covers the **subject agent
> only** and **aborts** the task with `FinalStatus.TOKEN_BUDGET_EXCEEDED`. They compose — set both
> for a hard ceiling on a simulated task.

**Grading simulated dialogs.** When a task uses `simulation:`, set `include_dialog: true` on any `llm_judge` / `agent_judge` criterion. Without it, the judge sees only the agent's outputs and may flag a fabricated-but-conceded premise as a hallucination by the agent. The dialog block is rendered with a rubric guard telling the judge to treat any claim made only by the simulated user as possibly invented, and not to penalize the agent for going along with it unless the grading prompt contradicts it.

**Experiment variants** can override any simulation field (persona, goal, constraints, n_trials, etc.) by setting a partial `simulation:` block on a variant — it is shallow-merged onto the task's simulation block. Useful experiment axes: simulator persona (terse vs. chatty), goal withholding, and n_trials for budget/quality tradeoffs.

### Scripted dialogs

Set `turns` instead of `persona` and `goal` to replay a fixed list of authored user turns, in order,
within ONE agent session. No LLM plays the user, so the dialog needs no `claude` CLI, no credentials
and no simulator route, and the user side costs nothing.

```yaml
simulation:
  enabled: true
  turns:
    - "What does the knowledge base say about onboarding?"
    - "And about reimbursements?"
working_directory_prefix: false        # Send each turn byte for byte.
```

- `turns[0]` is the first prompt, so the task sets no `initial_prompt` / `initial_prompt_file`. Each turn is sent as written (whitespace and newlines included) and must not be blank.
- `persona`, `goal`, `constraints`, `model`, `stop_token`, `stop_on_criteria_pass` and `check_criteria` have nothing to do in a script, so each must keep its default; a different value is rejected at load time. `max_turns` is derived from the 1–100 authored turns, so no second length setting is needed. Variant prompt overrides and mutations are rejected; replace `simulation.turns` instead.
- The dialog ends after the last turn with `stop_reason: script_exhausted`, whatever the criteria say. Criteria are checked once, after the last turn. `simulator_model` is `null` and the simulator token counts are `0`.
- A turn that still fails after its retries (a crash or a timeout), exhausts `run_limits.max_turns` (`agent_max_turns`) or breaches a `run_limits` budget ends the dialog: later turns are not sent, and what ran is recorded.
- `coder-eval execute` accepts a scripted dialog and finalizes it `NOT_GRADED`; `coder-eval evaluate` grades it afterwards from the recorded run.
- `max_total_tokens` and `n_trials` work as for a simulated dialog. `run_limits.task_timeout` bounds the whole dialog; `run_limits.turn_timeout` bounds each turn.
- `${row.<field>}` placeholders of a [`dataset`](#dataset) are substituted into each scripted turn.

Worked example, and where to read each turn's answer: [Dialog Mode → Scripted dialogs](DIALOG_MODE.md#scripted-dialogs).

## Command Telemetry

The framework automatically tracks all agent commands. No configuration needed.

**What's tracked:**
- Tool name and parameters
- Duration (millisecond precision)
- Status (success, error, unknown)
- Execution sequence within each turn

**Token usage** is also tracked (input/output tokens per turn) for cost analysis.

Results include aggregated statistics:

```json
{
  "command_stats": {
    "total_commands": 42,
    "commands_by_tool": { "Read": 15, "Write": 12, "Bash": 10 },
    "total_command_time_ms": 8543.2,
    "success_rate": 0.95,
    "slowest_commands": [...]
  }
}
```

## Complete Example

A full-featured task definition using most features:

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
    similarity_threshold: 0.7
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
