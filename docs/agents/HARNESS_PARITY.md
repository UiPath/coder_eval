# Run-Limit Parity

One task file must be the same task on every harness. This page tells you what each run limit
and each shared `agent` field means on each harness, and where the harnesses still differ.
The tables under [The table](#the-table) come from the contract that each harness declares.
`make generate` writes them between the markers. Do not edit that region by hand: edit the
contract and run `make generate` again. A test fails when the region and the registered
harnesses disagree.

`plan --strict` refuses a task that sets a field its harness marks `unsupported`, a
`permission_mode` outside that harness's modes, `run_limits.max_turns` or `expected_turns` on a
harness that does not count model turns, or an `allowed_tools` entry that the harness cannot
grant (the ungranted column below). Without `--strict`, `plan` drops such an input and prints a
warning; it drops an ungranted entry only when the list holds another entry. Some settings
`plan` always refuses, with or without `--strict`: an unknown tool name, an `allowed_tools` list
of ungranted entries only, `simulation.enabled` on a harness that cannot resume a session, and
`run_limits.max_usd` on a harness that reports no cost when no rate prices the model the run
launches with.

## The table

The three tables below state, per harness, which fields it honours, how it reports, and which
canonical tool names it has.

<!-- harness-parity:start -->
## What each harness honours

`unset` is the kind config's `permission_mode` default: the mode a task runs with when no layer sets one. An experiment you pass with `-e` can set another per kind, and `plan` shows the mode a task runs with.

| kind | system_prompt | plugin_skills | permission_mode | allowed_tools | disallowed_tools | permission modes | unset |
|---|---|---|---|---|---|---|---|
| `antigravity` | enforced | enforced | enforced | enforced | enforced | `bypassPermissions`, `plan` | `bypassPermissions` |
| `claude-code` | enforced | enforced | enforced | enforced | enforced | `acceptEdits`, `bypassPermissions`, `default`, `plan` | `bypassPermissions` |
| `codex` | enforced | enforced | unsupported | unsupported | unsupported | none | — |
| `delegate` | unsupported | enforced | unsupported | unsupported | unsupported | none | — |
| `freehand` | unsupported | enforced | unsupported | unsupported | unsupported | none | — |
| `grok-build` | enforced | enforced | enforced | enforced | enforced | `bypassPermissions`, `plan` | `bypassPermissions` |
| `none` | unsupported | unsupported | unsupported | unsupported | unsupported | none | — |
| `opencode` | enforced | enforced | enforced | enforced | enforced | `bypassPermissions`, `plan` | `bypassPermissions` |
| `pi` | enforced | enforced | enforced | enforced | enforced | `bypassPermissions`, `plan` | `bypassPermissions` |

## How each harness reports

| kind | transport | raw_kind | timing_basis | usage_granularity | cooperative_stop | reports_cost | hidden_model_calls | reports_first_output_latency | honours_route | empty_turn_exempt | session_resume | stall | version range |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `antigravity` | adapter | sdk_message | turn_clock | generation | yes | no | no | no | no | no | yes | 120s | any |
| `claude-code` | adapter | cli_line | turn_clock | generation | yes | yes | no | yes | yes | no | yes | 120s | >= 2.0.0 |
| `codex` | adapter | sdk_message | cli_epoch_ms | generation | yes | no | no | yes | no | no | yes | 120s | [0.156.1, 0.157.0) |
| `delegate` | cli | cli_line | turn_clock | generation | yes | no | no | no | no | no | yes | 120s | [1.202.0, 1.203.0) |
| `freehand` | cli | cli_line | turn_clock | generation | yes | no | no | no | yes | no | yes | 300s | >= 0.1.5 |
| `grok-build` | cli | cli_line | turn_clock | generation | yes | no | yes | no | yes | no | yes | 120s | >= 1.0.112 |
| `none` | cli | cli_line | turn_clock | turn | no | yes | no | no | no | yes | no | none | any |
| `opencode` | cli | cli_line | cli_epoch_ms | step | yes | no | no | no | no | no | yes | 120s | >= 1.18.0 |
| `pi` | cli | cli_line | turn_clock | step | yes | no | no | yes | no | no | yes | 120s | >= 0.85.0 |

## The canonical tool vocabulary

`agent.allowed_tools` and `agent.disallowed_tools` take canonical names. A name a harness
has no tool for is listed here: setting it restricts nothing on that kind. A tool in the ungranted
column cannot be in an allowlist: `plan --strict` refuses it, and `plan` drops it when the list
holds another entry.

The canonical names: `Agent`, `AskUserQuestion`, `Bash`, `Edit`, `Glob`, `Grep`, `NotebookEdit`, `Read`, `Skill`, `Task`, `TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`, `TodoWrite`, `ToolSearch`, `WebFetch`, `WebSearch`, `Write`.

| kind | mcp names | no equivalent | ungranted |
|---|---|---|---|
| `antigravity` | no | `NotebookEdit`, `Skill`, `TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`, `TodoWrite`, `ToolSearch` | `Agent`, `Task` |
| `claude-code` | yes | none | none |
| `codex` | no | the kind honours no tool list | — |
| `delegate` | no | the kind honours no tool list | — |
| `freehand` | no | the kind honours no tool list | — |
| `grok-build` | no | `Glob`, `NotebookEdit`, `Skill`, `TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`, `ToolSearch`, `WebFetch`, `WebSearch` | none |
| `none` | no | the kind honours no tool list | — |
| `opencode` | no | `AskUserQuestion`, `NotebookEdit`, `TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`, `ToolSearch` | none |
| `pi` | no | `AskUserQuestion`, `NotebookEdit`, `Skill`, `TaskCreate`, `TaskGet`, `TaskList`, `TaskUpdate`, `ToolSearch`, `WebSearch` | none |
<!-- harness-parity:end -->

## Timing capture

Every turn is divided into four wall-clock buckets. The record keeps them in
[`TurnEntry.timing`](../RECORD_FORMAT.md#timing), in milliseconds:

| Bucket | What it measures |
|---|---|
| `head_ms` | From the turn start to the opening of the first generation window. |
| `generation_ms` | Model generation, with tool time removed. |
| `tool_ms` | The union of the main-thread tool spans. |
| `tail_ms` | From the close of the last generation window to the turn end. |

The four buckets are disjoint, and together they cover the turn. The same rules apply on every
harness:

- **The generation windows tile the turn.** Each window opens where the previous one closed.
  A harness publishes the raw window that it measured.
- **Tool time comes out once, for every harness.** coder-eval removes the union of the
  main-thread tool spans that overlap a window. It uses the union, not the sum, because tool
  calls can overlap. A window that a tool covers completely reads `0.0`. That is a measurement.
- **`None` means "not measured".** It is never written as `0`.
- **A tool call needs both bounds to count.** A call without `execution_started_at` and
  `execution_completed_at` (see
  [`ObservationExtension`](../RECORD_FORMAT.md#observationextension)) adds nothing to `tool_ms`.
  A call that nobody saw finish closes with status `unknown` and has no duration.

Each agent step also has its own `generation_ms`, in
[`AgentStepExtension`](../RECORD_FORMAT.md#agentstepextension). A turn's `duration_ms`
([`TurnEntry`](../RECORD_FORMAT.md#turnentry)) is the wall clock that its four buckets divide.
The row sums the turns, and calls the head and tail sums `startup_ms` and `teardown_ms`
([`RowSummary`](../RECORD_FORMAT.md#rowsummary)). The task report shows the rest of the task's
wall clock of the execute phase as "Unaccounted (incl. setup)": the setup, the post-run and
the time between turns. That value is signed: a negative value means that two buckets
overlapped. Grading runs after the execute phase, so it is not in it; the page shows it on its
own line.

Two columns in [How each harness reports](#how-each-harness-reports) change how you read these
numbers:

- **`timing_basis`.** With `turn_clock`, coder-eval takes every stamp of a turn from one clock:
  one wall-clock reading plus the monotonic clock. The turn bounds and the tool spans then
  cannot disagree, and a wall-clock step inside the turn cannot move them. With
  `cli_epoch_ms`, the windows and the main-thread tool spans use the CLI's own epoch
  milliseconds. Deadlines always use the monotonic clock, so a deadline never moves when the
  wall clock steps.
- **`usage_granularity`.** It tells how often usage arrives: once per model generation, once
  per agent-loop step, or once per turn. A token or USD budget can overshoot by one such report.

### Time to first token

A harness whose `reports_first_output_latency` column is `yes` can record `first_output_latency_ms`
on a main-thread agent step, in [`AgentStepExtension`](../RECORD_FORMAT.md#agentstepextension): the
time from the start of the step's model request to its first output item. Its page gives the marker
and the caveats. A request that ends before any output gives no step, or a step whose value is
`None` (a failed Pi try, a Claude Code API error), so a mean over the steps leaves out some of the
longest waits. Claude Code reports it from CLI 2.1.108 on; with an older CLI every step is `None`.
The value is in `trajectory.json` and, for evalboard, on each assistant message of `task.json`. It is
not a fifth time bucket: `generation_ms` normally includes the same wait, because
[the windows tile the turn](#timing-capture). On the first message of a turn the wait can be in
`head_ms` instead. So do not add the two. Each harness starts the clock at a different point, so do
not compare the value between harnesses.

On every other harness the field is `None`. The streams of Antigravity, Delegate and Grok Build do
not mark a model request. OpenCode sends each message whole, so its first output has no mark.
Freehand prints nothing for a reply that starts with a tool call until the reply ends.

`head_ms` is the nearest turn-level value: the time until the first generation window of the turn
opens. On Claude Code the window opens at the message's `message_start`, just before its first
output item. On a harness that opens the window when the step starts (Pi), the wait for the output
is in `generation_ms` and not in `head_ms`. It can also hold a process start and the request
dispatch, and coder-eval does not split it.

### Known divergences

- **No cache-write bucket on Antigravity.** Antigravity leaves `cache_creation` as `None`, so
  `run_limits.count_cache_creation` has no effect there. Codex reports its cache writes from
  0.156.1 on. See [Codex](CODEX.md#telemetry) and [Antigravity](ANTIGRAVITY.md#telemetry).
- **Cost.** A harness whose `reports_cost` column is `no` gets its price from the rate card. A
  `max_usd` task on it needs a model that the rate card prices: `agent.model`, or the harness's own
  default.
- **Sub-agents.** OpenCode and Pi do not expose nested generations, and Antigravity sends a
  sub-agent's steps on the main stream. Their tokens are not grouped per sub-agent. Codex reads
  a sub-agent's rollout file after the turn and records its generations, with each command that
  a code-mode script ran as a call of its own.
- **A stopped Claude Code turn.** It ends before the CLI's final result line. Its usage comes
  from the per-message lines and the rate card, and it can be a little lower than the bill.
- **Delegate's late generation close.** A tool call that the model asks for after the previous
  tool result joins the open generation. A token or USD budget can see that generation one model call later.
- **Grok Build's held generation close.** grok writes the tool calls of a generation after its
  `usage` line, so a generation closes at the next model-side line of its thread, at the end of the
  call that spawned its thread, or at `end`. A token or USD budget can see that generation one model
  call later. While exactly one foreground sub-agent is open, its lines book on its own thread;
  with more than one, with a background spawn and with a `workflow` run, they book on the main
  thread. See [Grok Build](GROK_BUILD.md#known-limitations).
- **Freehand's journal join.** The usage of each generation comes from Freehand's session
  journal, which the runner reads about each 0.5 s, and the status of each `bash` call that ran
  from the suffix of its result on stdout. A generation, or a call that did not run or whose result
  has no suffix, that has no journal record waits for a record of a later call, so a token or USD
  budget, a `max_turns` or a `max_tool_calls` stop can see it one model call later. A call that
  did not run is `unknown`, or `error` with the text of its `tool_error` record. See
  [Freehand](FREEHAND.md#known-limitations).
- **OpenCode's tool events.** A `tool_use` event arrives when the tool completes, so OpenCode
  reports no boundary between calls. The tool-call cap can overshoot.

<a id="max_turns-counts-visible-turns-on-codex-and-antigravity"></a>

## `max_turns` counts model API calls on every harness

`run_limits.max_turns` counts main-thread model turns, one per model response, on every harness
that accepts it. A harness counts model turns only when it can stop cooperatively
(`cooperative_stop`) and reports usage per response (a `usage_granularity` that is not `turn`).
`plan --strict` refuses `max_turns` and `expected_turns` on any other harness, and `plan` drops them
with a warning (see the columns above).

The rules are the same on every harness:

- **One count per task.** The count runs across the whole task: every retry attempt and every
  dialog turn.
- **The main thread only.** A sub-agent's model turns do not count.
- **The cap fires when turn N+1 starts.** With `max_turns: N`, the monitor latches the cap when
  the harness opens model turn N+1. The runner stops the agent at its next poll, so a part of
  that turn can still land. `model_turns` in the record is then N+1.
- **It bounds model turns, not tool calls.** One model response can ask for several tool calls.
  Use `run_limits.max_tool_calls` to cap tool calls.

Each harness opens a model turn at its own signal: Claude Code at a new main-thread message id,
OpenCode at `step_start`, Pi at `turn_start`, Grok Build at the first model-side line (`thought`,
`text` or `usage`) of a new generation, Freehand at each stdout `model_call` line, and Codex,
Antigravity and Delegate at the first model output of a new generation.

In dialog mode, a model-turn cap ends the dialog with `stop_reason: run_limit_exceeded`. That is
not `simulation.max_turns`, which caps the exchanges (see
[How a dialog ends](../DIALOG_MODE.md#how-a-dialog-ends)).

### What a capped run looks like

A cap is a clean stop, not an error:

- **The outcome.** `execution.json` records `outcome: MODEL_TURN_CAP` for `max_turns`, or
  `TOOL_CALL_CAP` for `max_tool_calls`.
- **The status.** The criteria are still checked. When the grade passes, the status is
  `SUCCESS`. When it fails, the status is `MODEL_TURNS_EXHAUSTED` or `TOOL_CALLS_EXHAUSTED`,
  in the `failed` category. In `task.json`, the first is `MAX_TURNS_EXHAUSTED`.
- **The row.** `max_turns_exhausted` or `tool_calls_exhausted` is `true`
  ([`RowSummary`](../RECORD_FORMAT.md#rowsummary)). `run.md` adds the warning
  "max_turns exhausted" or "tool-call cap reached". In a variant comparison, the status icon
  is `M` or `C`.
- **No retry.** The runner retries only a crashed attempt.
- **Unfinished calls.** A tool call that was still open when the runner stopped the agent is
  recorded with status `unknown`. It is not dropped, so the trajectory shows what the stop
  interrupted.

## What a timeout looks like

A timeout is a failure on every harness. When `run_limits.turn_timeout` runs out, the runner
writes a `deadline_expired` line, interrupts the harness, and reaps its processes. It kills a
process that ignores the interrupt. Then:

- The turn ends with status `timeout`, and the attempt's outcome is `TIMEOUT`.
- The status is `TIMEOUT`, in the `failed` category. A timeout outranks every verdict, so a
  passing criterion cannot change it. Only the deterministic, read-only criteria and a
  `run_command` declared `read_only` still run, as diagnostics, and they do not score the row. No
  judge runs.
- The turn keeps what the stream carried before the kill, and `TurnEntry.error` holds the
  reason.
- The row's cost is a floor: `cost.complete` is `false`, because the kill lost a turn in
  flight.
- The runner does not retry a timeout.

`run_limits.task_timeout` starts at the first turn. The workspace build and `pre_run` are
outside it. The runner cuts each attempt's turn budget to what the task deadline leaves, so a
task deadline ends a turn in the same way, and the outcome is also `TIMEOUT`.

Antigravity can close a turn before its deadline, for the reason in the next section.

## Antigravity backgrounds anything over 10 seconds

The Antigravity local harness moves a slow shell command to the background and gives the model
a task id instead of the result. The binary does this itself, and coder-eval does not set the
threshold: 10 seconds is what one binary version was seen to do. The model can then finish its reply while the job still runs.

What the harness does about it:

- **A job that ends inside the budget.** The binary wakes the conversation, the call closes,
  and the model replies again. The turn completes normally.
- **A turn that waits on a backgrounded job.** The model finished its reply, a shell command
  (`run_command`) is still active, and nothing asked for a stop. At 0.8 of `turn_timeout`, the
  harness closes the stream. The turn is `completed` and graded. The call stays unresolved, with
  status `unknown` and no duration.
- **Any other open turn.** The harness does not close it. The runner's deadline ends it as
  `TIMEOUT`.
- **No `turn_timeout`.** When `task_timeout` is set, the turn budget is the time the task
  deadline leaves, and the same 0.8 rule applies to it. With neither limit, the harness closes a
  turn that waits on a backgrounded job after 10 minutes. Any other open turn then has no bound,
  and the harness waits for the stream.

So a job that never finishes gives an ordinary grade on Antigravity, where the same task on
another harness ends as `TIMEOUT`.

## Timeouts are not turn caps

The three limits end a run in different ways:

| Limit | What it bounds | How the run ends |
|---|---|---|
| `max_turns`, `max_tool_calls` | Model turns or tool calls, across the whole task | A clean stop. The grade decides between `SUCCESS` and `MODEL_TURNS_EXHAUSTED` or `TOOL_CALLS_EXHAUSTED`. |
| `turn_timeout` | The wall clock of one agent call | `TIMEOUT`, whatever the criteria say. |
| `task_timeout` | The wall clock of all the agent's turns, from the first turn | `TIMEOUT`, whatever the criteria say. |

Do not use a timeout as a turn cap. A capped task must not look like a task whose harness
stopped responding.

`plan` warns when `task_timeout` is larger than `turn_timeout`: a larger task timeout cannot
make one agent call longer than `turn_timeout`.

The `stall` column in [How each harness reports](#how-each-harness-reports) is a third wall-clock
limit. When the stream is quiet for that long while a generation is open and no tool runs, the
runner ends the attempt as `crashed`, not as a timeout. A crashed attempt that started no tool
call is retried; when the last attempt crashes, the status is `ERROR`.

<a id="agentpluginspath-accepts-different-depths-per-harness"></a>

## `agent.plugins[].path` is read the same way on every harness

`plan` reads a `path` in one way, and every harness gets the skills from that reading. A path can be:

- a plugin root: `<path>/skills/<name>/SKILL.md`, plus any skill paths that the plugin's
  `.claude-plugin/plugin.json` declares;
- a single-skill plugin: `<path>/SKILL.md`;
- a bare skills directory: `<path>/<name>/SKILL.md`.

A skill's name is the `name` in its `SKILL.md` frontmatter, else its directory name. `plan`
records the names, and it refuses a `plugins` list that offers no skill at all. A
[`skill_triggered`](../TASK_DEFINITION_GUIDE.md#skill_triggered) criterion whose `skill_name`
is not offered also fails `plan`.

Claude Code takes a plugin directory. For a bare skills directory, coder-eval wraps it as a
plugin whose `skills/` is that directory, so the skills load. The other harnesses get the
directories that hold the skills.

What reaches the agent depends on the driver. Under an isolated driver such as docker, only the
skill directories are copied in. A plugin's agents, commands, hooks and MCP servers do not
travel (see [Claude Code](CLAUDE_CODE.md#skills-and-plugins)). With `driver: tempdir`, the CLI
reads the authored folders as they are.

`skill_triggered` finds engagement in a `Skill` tool call, or in a tool call whose arguments
name `skills/<name>/`, unless the call was refused (`permission_denied`; see
[`skill_triggered`](../TASK_DEFINITION_GUIDE.md#skill_triggered)). A call that failed (`error`)
engages. On a harness without a `Skill` tool, the agent engages a skill by reading its files.
Write the plugin root, so that the read path holds `skills/<name>/`.

<a id="pi-enforces-system_prompt-but-not-the-tool-allowlists"></a>

## Pi enforces `system_prompt` and the tool allowlists

Pi's row in [What each harness honours](#what-each-harness-honours) shows the fields it honours.
This is how it maps them:

- **`system_prompt`** goes to `--append-system-prompt`, with semantics `append`.
- **`allowed_tools`** becomes `--tools`, in Pi's own tool names. When no name has a Pi
  equivalent, the harness passes `--no-tools`, so the agent has no tools.
- **`disallowed_tools`** becomes `--exclude-tools`. With an allowlist, the denied names are
  removed from `--tools`.
- **Tool names.** You write canonical names, and `plan` refuses an unknown one. A canonical
  name that Pi has no tool for restricts nothing (see
  [The canonical tool vocabulary](#the-canonical-tool-vocabulary)).
- **`permission_mode`.** The mode `plan` denies the Write, Edit and Bash equivalents.
  `bypassPermissions` runs every permitted tool. `plan --strict` refuses a mode outside Pi's
  "permission modes" cell. Every run passes `--no-approve`, so a run never
  waits for approval.
- **Skills need `read` or `bash`.** Pi lists the staged skills only when one of them is in its
  final tool set. `plan` refuses a task with `plugins` whose tool fields leave neither.
- **Built-in retry.** Pi can retry a provider error inside one invocation. A later step that
  does not end in an error clears the error, and the turn stays `completed`.

Tool restrictions limit which tools the model can call, not what a permitted `bash` call does.
Use the docker driver for untrusted runs. Full detail: [Pi](PI.md#config-fields-and-their-pi-flags).

## Reproducing

`tasks/run_limits/` holds one fixture per limit:

- `max_turns_cap.yaml` asks for 12 chained files under `max_turns: 4`.
- `max_tool_calls_cap.yaml` asks for the same work under `max_tool_calls: 4`.
- `turn_timeout.yaml` runs a 240-second command under `turn_timeout: 45`.
- `subagent_cap.yaml` (Claude Code only) asks for a sub-agent under `max_tool_calls`. It sets
  no `allowed_tools`, so the CLI offers its own set, `Agent` included.

`tasks/smoke_task_timeout.yaml` covers `task_timeout`. Run a fixture with `--type` set to each
harness (for example `--type pi`) and compare the outcomes with this page.

## Related

- [Claude Code](CLAUDE_CODE.md) · [Codex](CODEX.md) · [Antigravity](ANTIGRAVITY.md) ·
  [OpenCode](OPENCODE.md) · [Pi](PI.md) · [Grok Build](GROK_BUILD.md) · [Freehand](FREEHAND.md) ·
  [Delegate](DELEGATE.md)
- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md#run-limits): the `run_limits` block
- [`RunLimits` reference](../TASK_REFERENCE.md#runlimits): every field and its default
- [Record format](../RECORD_FORMAT.md): the timing, outcome and status fields
- [Dialog mode](../DIALOG_MODE.md#how-a-dialog-ends): how a limit ends a dialog
