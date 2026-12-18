# 0018. The Codex, OpenCode, Pi and Antigravity harnesses

## Context

Beside Claude Code (ADR 0017), `harnesses/` holds the Codex, OpenCode, Pi and Antigravity plugins
and the agentless `none` kind. Grok Build (ADR 0024) and Delegate (ADR 0023) have ADRs of their own.
Each stream says different things about the model, the errors, the usage and the tools, and a
vendor can hide a fact that no field carries.

## Decision

- <a id="each-harness-has-one"></a>**Each harness has the one transport shape that its vendor's
  richest stream needs.** Claude Code, Codex and Antigravity are `adapter`; Codex runs the
  app-server SDK, whose stream carries the usage per generation, `agentMessage/delta` and
  `turn/diff`. OpenCode, Pi, Grok Build and Delegate are `cli`: their NDJSON needs only a read
  loop under the runner's deadline.
- <a id="codex-s-interrupt-cooperative"></a>**Codex's interrupt is cooperative, so the sweep always
  follows it.** `handle.interrupt()` only asks the app-server to stop, and a tool's child can
  outlive it. A turn cancelled while it streams closes the client first, because only the close
  wakes the read.
- <a id="antigravity-runs-local-harness"></a>**The host closes an Antigravity turn that waits on a
  backgrounded job.** The pinned SDK never reports a turn idle while a backgrounded job runs, so
  `AntigravityHarness.during` reads the decoder once, at 0.8 of the turn budget or, for a turn with
  no budget, at `NO_BUDGET_CLOSE_SECONDS`, and sends `close` when the reply finished over a
  `run_command` still `ACTIVE` and nothing asked for a stop. Only a `run_command` is a process left
  running on purpose; a subagent left `ACTIVE` is work that the root resumes when it is notified,
  so its turn is not finished and is left to the deadline.
- <a id="antigravity-usage-paired-at-queue"></a>**An Antigravity usage reading is paired with the step
  update that the SDK queues next.** The binary sends each usage update between two step updates:
  after the updates that bring the generation, and before the next update, which can be the same
  step still `ACTIVE`. The SDK sets its cumulative usage on its reader task and gives the step
  updates to the adapter through a queue, so a reading that the adapter takes when it reads a step
  can be behind the step or ahead of it. The adapter wraps `put` on the pinned SDK's internal step
  queue and keeps, for each step update, the cumulative usage that the SDK held when it queued the
  update. It stores that reading before it stores the update, and the final reading after the
  last, so the decoder gets each usage report in wire order.
- <a id="antigravity-fresh-input-excludes-cache"></a>**An Antigravity rise books the prompt tokens
  less the cached tokens as fresh input, and leaves the fresh input unmeasured when the cached count
  is unmeasured or larger.** The pinned SDK's `prompt_token_count` holds the cached tokens and
  `total_token_count` is prompt + candidates + thoughts (measured live). A negative difference means
  the SDK changed what it counts, so it is not clipped to `0` (R04). The contract reports usage per
  generation, so the reducer refuses a generation with unmeasured fresh input and the turn crashes
  rather than book a made-up fresh input.
- <a id="antigravity-turn-waits-stderr-drain"></a>**An Antigravity turn returns after the SDK's
  stderr drain reaches the end of the binary's stderr, or after `STDERR_DRAIN_SECONDS`.** The pinned
  SDK drains the binary's stderr on a thread that `disconnect` waits for at most one second
  (`join(timeout=1.0)`), so a turn that returns at once can write its end mark before the binary's
  last stderr line. The adapter tees the drain
  and, after `disconnect`, waits for each drain to reach the end of its stderr. The wait has a
  limit, because a binary that holds its stderr open must not hold the turn open.
- <a id="antigravity-restriction-denies-subagent"></a>**An Antigravity run with a tool restriction
  (an allowlist, a deny list or `plan`) denies both subagent calls, `invoke_subagent` and
  `run_workflow`, by policy and keeps subagents on.** `run_workflow` runs a script whose `agent`
  steps are subagents, so a deny of `invoke_subagent` alone lets a model start subagents through it
  (measured live). The pinned SDK names each call the same way in the step stream and in its
  pre-tool hook. A subagent's own calls are outside the root agent's policies, so an allowlist that
  names `Agent` asks for a subagent that no restriction holds. The harness declares `Agent` (and so
  its alias `Task`) as `ToolNameMap.ungranted`: `plan --strict` refuses them in an allowlist, and
  `plan` drops them with a warning (ADR 0014#lenient-drop-removes-unhonoured).
- <a id="cli-harness-no-stdin"></a>**A CLI harness with no stdin payload gets `stdin=DEVNULL`.**
  OpenCode and Pi read a non-TTY stdin to its end, so a pipe would hang them.
- <a id="applied-model-read-back"></a>**The applied model is read back where the stream names it,
  and the reducer keeps the last value.** A decoder keeps no state for it: the last non-`None` value
  wins, so a resumed turn states it again. A vendor that renames the field leaves `None`, which
  reads as "never read back", not as a wrong model.
- <a id="codex-error-will-retry"></a>**A Codex error with `will_retry: true` is a `ProviderRetried`,
  and every Codex error kind comes from `codex_error_info`.** Only the literal `true` counts;
  anything else is a `HarnessError`, and a `failed` `turn/completed` still crashes the turn.
- <a id="codex-skills-are-copies"></a>**A Codex skill is a copy of the staged skill, made before
  each turn and removed when the turn ends.** The adapter replaces whatever is at
  `.agents/skills/<name>` with a copy of the staged folder, and removes each copy when the turn
  completes, fails, stops or is cancelled. So an edit that the agent makes to its copy does not
  reach the next turn, a grade command that walks the workspace does not read the skill's files as
  the agent's work, and a grade command reads the staged tree through `PLUGIN_DIRS`. An adapter that
  is killed cannot remove its copies; `.agents` is a dependency tree, so the kept workspace and the
  docker capture drop them.
- <a id="codex-command-text-as-reported"></a>**Codex's command text is stored as Codex reports it,
  wrapper included, on every host, in the app-server stream and in a child's rollout records.**
  POSIX reports `/bin/zsh -lc '…'` and Windows a PowerShell or `cmd /c` wrapper; `command_executed`
  searches the text (`re.search`), so an unanchored pattern matches on both, and no host unwraps.
- <a id="codex-pins-output-cap-web"></a>**Every Codex app-server pins a 10000-token tool output cap
  and switches web search off.** Without a cap the binary takes it from its model catalog, so a
  model outside the catalog (a custom provider's deployment name) gets another cap, and scores move
  with the model name. A run must not depend on the live web, and `allowed_tools` is unsupported on
  Codex, so no task setting could switch web search off. Both go on the app-server argv, as the
  plugin sync does, so they hold for every thread the app-server opens, a sub-agent's included. The
  binary ignores an unknown key, so a test pins the key names.
- <a id="codex-effort-on-turn"></a>**A Codex `effort` goes on each `turn/start` of the root
  thread; with none set, nothing is sent and the model's default applies.** The turn's `effort` is
  a typed SDK parameter, and a `-c` key on the argv is one the binary ignores when it is misspelled.
  A sub-agent's effort is what the binary chooses when it spawns the child, so this setting covers
  the root thread only. The run records the requested value (`agent.effort`); the stream reports no
  applied per-turn effort, so none is read back.
- <a id="codex-v2-spawn-started-item"></a>**A Codex multi-agent v2 `subAgentActivity` of kind
  `started` is the spawn; its other kinds record nothing.** The model selects the shape (on CLI
  0.156.1, `gpt-5.6-terra` spawns through v2 and `gpt-5.6-luna` through v1), so the decoder reads a
  `started` item as the v1 `collabAgentToolCall` spawn, and one path registers a child from either.
- <a id="codex-compaction-completed-item"></a>**A Codex `contextCompaction` item is a compaction
  when it completes** (ADR 0005#compaction-is-system-step); its `item/started` records nothing, so
  one compaction is one step.
- <a id="codex-child-rows-from-records"></a>**A Codex child's code-mode `exec` script is recorded as
  the commands it ran, and a rollout call's status comes from its output.** Each `CommandExecution`
  record that a script wrote is a `Bash` row with its own exit code, and each `FileChange` record a
  `Write` row; a script that wrote no record stays one `exec` row. A direct call's status comes from
  its output header, and a call with no result is `unknown`. A record with no exit code is
  `unknown`, and an app-server `commandExecution` with none is `error`, except a declined command.
  The record's command still ran when its script yielded, and the command statistics count an
  `error` as a failed command but an `unknown` as neither a success nor a failure. An item status
  `declined` ends the call `permission_denied` before the exit code is read: a `fileChange` and a
  `commandExecution`, streamed or read from a rollout, through `contract.py::ENDED_STATUSES`.
- <a id="codex-fork-read-from-own-settings"></a>**A forked Codex child is read from its own
  `thread_settings_applied`; a fork with no such event is read whole.** A fork copies the parent's
  history ahead of its own, and that history is not the child's work.
- <a id="pi-provider-error-agent"></a>**A Pi provider error is `AGENT_CRASH`.** Pi's error carries
  an `errorMessage` and no status, code or kind, and no kind is read from text. A Pi error step
  stays pending until the next step decides it, because Pi retries a failed request itself and a
  fact cannot be taken back.
- <a id="pi-refuses-unreadable-skills"></a>**Pi refuses staged skills that its tool set cannot
  read.** Pi lists staged skills only when `read` or `bash` is active, so `PiHarness.preflight`
  refuses `plugins` when neither is; it adds no tool.
- <a id="opencode-bucket-present-tokens"></a>**An OpenCode bucket that a present `tokens` object
  omits is unmeasured, never `0`.** Under `STEP` the reducer refuses a step whose `input` or
  `output` is unmeasured and crashes the turn; `output` is `output + reasoning`, so an omitted
  `reasoning` makes it unmeasured.

## Alternatives rejected

- **A symbolic link to each staged Codex skill.** Node gives the main module's `import.meta.url` as
  the real path and `process.argv[1]` as the path that it was given. A skill script that runs
  `main()` only when the two are equal exits 0 through a link and does nothing. A workspace `rglob`
  does not go into a linked folder either.
- **A copy that stays in the workspace after the turn.** A grade command that walks the workspace,
  such as `find . -name '*.md'`, reads every skill file as the agent's work and fails the task.
- **`NODE_OPTIONS=--preserve-symlinks-main` beside the link.** It also changes how node runs each
  link of the agent's own projects, such as `node_modules/.bin`, whose relative imports then fail.
- **A hard link to each staged file.** A write through it changes the staged file that the grade
  reads, and it cannot cross from the skill tree to a bind-mounted workspace.
- **A kind parsed from the Pi `errorMessage` text.** A reworded vendor message would change how many
  times a paid run is tried again.
- **A `HarnessError` on every Codex `error` notification or Pi error step.** A request that the
  vendor recovered would crash the turn.
- **Adding `read` for Pi when the skills need it.** It grants a tool that the task did not allow.
- **An Antigravity reading taken after, or before, each step that the adapter reads.** The SDK's
  reader task can be behind the adapter or ahead of it. Then a generation merges with the next one,
  or each usage report bills the generation before its own.
- **The SDK's step hooks.** They are private (`_PreStepHook`), as the step queue is, and they run
  only when the agent has a hook runner.

## Consequences

- A vendor bump re-reads the vendor lines that a decision names and re-records the golden streams.
- A Codex or Pi turn whose provider failed once and then recovered is `COMPLETED`, with each retried
  request on `TurnEntry.provider_retries`.
- A Codex v2 spawn names no model, so a child generation that names none is priced at the
  requested model (`kernel/attempt_state.py::generation_model`). A v2 `wait` names no child
  (`receiver_thread_ids: []`), so the child's reply comes only from its rollout.
- A Codex CLI up to 0.147 writes no `item_completed` records, so its child's scripts stay `exec`
  rows. A mined rollout item with no `status` reads `is_error` (true is `error`, else `success`), so
  `aggregate --rederive` of a stored run keeps its grades (ADR 0004#replay-rederive-read-stream).
- Under an Antigravity tool restriction the model can still define and list subagents: the
  policy does not check those steps, `define_subagent` writes an `agent.md` under the SDK's app
  data dir, not in the workspace, and the spawn stays denied. A restricted run that tries a
  subagent spends a few model turns on refused calls, and they count against `max_turns`.
- A new harness states its transport, how it reads back the model, and which vendor field names its
  error kind; a vendor with no structured error field gets `AGENT_CRASH`.
