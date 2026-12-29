# 0018. The Codex, OpenCode, Pi and Antigravity harnesses

## Context

This ADR holds the Codex, OpenCode, Pi and Antigravity plugins; ADR 0017, ADR 0023, ADR 0024 and ADR
0025 hold Claude Code, Delegate, Grok Build and Freehand. Each stream says different things about
the model, the errors, the usage and the tools, and a vendor can hide a fact that no field carries.

## Decision

- <a id="each-harness-has-one"></a>**Each harness has the one transport shape that its vendor's
  richest stream needs.** Codex runs the app-server SDK, whose stream carries the usage per
  generation, `agentMessage/delta` and `turn/diff`; a `cli` kind's NDJSON needs only a read loop
  under the runner's deadline (arch#six-built-ins-two).
- <a id="each-instance-own-home"></a>**Each Grok Build, Freehand and Delegate instance names its own
  folder under the agent HOME.** On tempdir that is the host HOME, so two replicates must not share
  one config or one set of skill copies. The folder does not change between a replicate's turns, so
  a resumed Grok Build or Freehand turn finds its session.
- <a id="codex-s-interrupt-cooperative"></a>**Codex's interrupt is cooperative, so the sweep always
  follows it.** `handle.interrupt()` only asks the app-server to stop, and a tool's child can
  outlive it. A turn cancelled while it streams closes the client first, because only the close
  wakes the read.
- <a id="antigravity-runs-local-harness"></a>**The host closes an Antigravity turn that waits on a
  backgrounded job.** The pinned SDK never reports a turn idle while a backgrounded job runs, so
  `AntigravityHarness.during` reads the decoder from late in the turn
  (arch#values-other-harnesses) until its end, and sends `close` when the reply finished over a
  `run_command` still `ACTIVE` and nothing asked for a stop. A subagent left `ACTIVE` is work that
  the root resumes when notified, so its turn is left to the deadline.
- <a id="antigravity-usage-paired-at-queue"></a>**An Antigravity usage reading is paired with the
  step update that the SDK queues next.** The SDK sets its cumulative usage on its reader task and
  gives the step updates to the adapter through a queue, so a reading taken when the adapter reads a
  step can be behind it or ahead of it. The adapter wraps `put` on the pinned SDK's internal step
  queue and keeps the usage held then, so the decoder gets each usage report in wire order.
- <a id="antigravity-turn-waits-stderr-drain"></a>**An Antigravity turn returns after the SDK's
  stderr drain reaches the end of the binary's stderr, or after `STDERR_DRAIN_SECONDS`.** A turn
  that returns at once can write its end mark before the binary's last stderr line. The wait has a
  limit, because a binary that holds its stderr open must not hold the turn open.
- <a id="antigravity-restriction-denies-subagent"></a>**An Antigravity run with a tool restriction
  (an allowlist, a deny list or `plan`) denies both subagent calls, `invoke_subagent` and
  `run_workflow`, by policy and keeps subagents on.** `run_workflow` runs a script whose `agent`
  steps are subagents, so a deny of `invoke_subagent` alone lets a model start subagents through it.
  A subagent's own calls are outside the root agent's policies, so an allowlist that names `Agent`
  asks for a subagent that no restriction holds. The harness declares `Agent` (and so its alias
  `Task`) as `ToolNameMap.ungranted`: `plan --strict` refuses them in an allowlist, and `plan` drops
  them with a warning (ADR 0014#lenient-drop-removes-unhonoured).
- <a id="codex-resent-usage-no-turn"></a>**A Codex usage notice that repeats the previous one books
  nothing.** Before each reconnect the app-server sends `thread/tokenUsage/updated` again with the
  same `total`, so a reconnect does not count toward `run_limits.max_turns` and books no token twice
  (ADR 0017#synthetic-message-no-model-turn).
- <a id="codex-stream-retries-ride-out"></a>**The custom provider reconnects a dropped stream
  `contract.STREAM_MAX_RETRIES` times.** A rate limit inside the stream ends the turn after the
  binary's default reconnects, and the turn cannot be tried again after tool calls (ADR
  0006#retry-needs-attempt-zero). The default provider keeps the binary's values.
- <a id="codex-message-text-without-deltas"></a>**A Codex agent message that streamed no delta is
  the turn's text when it completes.** The app-server can complete an `agentMessage` with text and
  no delta before it (an async question). The decoder then emits the text as one `TextDelta`,
  because `agent_output` joins the turn's `TextDelta`s.
- <a id="codex-skills-are-copies"></a>**A Codex skill is a copy of the staged skill, not a link,
  made before each turn and removed when the turn ends.** The adapter replaces whatever is at
  `.agents/skills/<name>` with a copy of the staged folder. So an edit that the agent makes to its
  copy does not reach the next turn, and a grade command does not read the skill's files in the
  workspace as the agent's work; it reads the staged tree through `PLUGIN_DIRS`.
- <a id="codex-command-text-as-reported"></a>**Codex's command text is stored as Codex reports it,
  wrapper included, on every host, in the app-server stream and in a child's rollout records.**
  POSIX reports `/bin/zsh -lc '…'` and Windows a PowerShell or `cmd /c` wrapper; `command_executed`
  searches the text (`re.search`), so an unanchored pattern matches on both, and no host unwraps.
- <a id="codex-pins-output-cap-web"></a>**Every Codex app-server pins a 10000-token tool output cap
  and switches web search off.** Without a cap the binary takes it from its model catalog, so a
  model outside the catalog (a custom provider's deployment name) gets another cap, and scores move
  with the model name. A run must not depend on the live web, and `allowed_tools` is unsupported on
  Codex, so no task setting could switch web search off (`launch.py::PINNED_LIMITS`).
- <a id="codex-effort-on-turn"></a>**A Codex `effort` goes on each `turn/start` of the root
  thread; with none set, nothing is sent and the model's default applies.** The turn's `effort` is
  a typed SDK parameter, and a `-c` key on the argv is one the binary ignores when it is misspelled.
- <a id="codex-v2-spawn-started-item"></a>**A Codex multi-agent v2 `subAgentActivity` of kind
  `started` is the spawn; its other kinds record nothing.** The model selects the shape, so the
  decoder reads a `started` item as the v1 `collabAgentToolCall` spawn, and one path registers a
  child from either.
- <a id="codex-child-rows-from-records"></a>**A Codex child's code-mode `exec` script is recorded as
  the commands it ran, and a rollout call's status comes from its output.** A script that wrote no
  record stays one `exec` row. `rollout.py` holds the status rules.
- <a id="pi-provider-error-agent"></a>**A Pi provider error that Pi does not recover is
  `AGENT_CRASH`; one that Pi or Codex recovers is a `ProviderRetried`, never a crash.** Pi's error
  carries an `errorMessage` and no status, code or kind, and no kind is read from text. It stays
  pending until the next step decides it, because Pi retries a failed request itself and a fact
  cannot be taken back. Codex marks its retry with `will_retry: true`, and every Codex error kind
  comes from `codex_error_info`.
- <a id="pi-refuses-unreadable-skills"></a>**Pi refuses staged skills that its tool set cannot
  read.** Pi lists staged skills only when `read` or `bash` is active, so `PiHarness.preflight`
  refuses `plugins` when neither is; it adds no tool.
- <a id="opencode-bucket-present-tokens"></a>**An OpenCode bucket that a present `tokens` object
  omits is unmeasured, never `0`.** `output` is `output + reasoning`, so an omitted `reasoning`
  makes it unmeasured.

## Alternatives rejected

- **A symbolic link to each staged Codex skill.** A skill script that runs `main()` only when Node's
  `import.meta.url` (the real path) equals `process.argv[1]` (the given path) exits 0 through a link
  and does nothing.
- **`NODE_OPTIONS=--preserve-symlinks-main` beside the link.** It also changes how node runs the
  links of the agent's own projects.
- **A hard link to each staged file.** A write through it changes the staged file that the grade
  reads, and it cannot cross to a bind-mounted workspace.
- **A kind parsed from the Pi `errorMessage` text.** A reworded vendor message would change how many
  times a paid run is tried again.
- **`agent_output` built in the kernel from the text blocks.** It changes `agent_output` for every
  harness to close a gap that only Codex has.
- **A Codex message's "streamed" mark kept per item id.** The synthetic streams converted from 0.12
  send their deltas with no `item_id`.
- **Adding `read` for Pi when the skills need it.** It grants a tool that the task did not allow.
- **An Antigravity reading taken after, or before, each step that the adapter reads.** A generation
  merges with the next one, or each usage report bills the generation before its own.
- **Coalescing step updates in the Antigravity adapter.** It drops raw stream states
  (arch#rule-raw-stream-truth).
- **The SDK's step hooks.** They are private, as the step queue is, and they run only when the agent
  has a hook runner.

## Consequences

- A vendor bump re-reads the vendor lines that a decision names and re-records the golden streams.
- A Codex or Pi turn whose provider failed once and then recovered is `COMPLETED`, with each retried
  request on `TurnEntry.provider_retries`.
- A Codex v2 spawn names no model, so a child generation that names none is priced at the
  requested model (`kernel/attempt_state.py::generation_model`). A v2 `wait` names no child
  (`receiver_thread_ids: []`), so the child's reply comes only from its rollout.
- A restricted Antigravity run that tries a subagent spends a few model turns on refused calls, and
  they count against `max_turns` (arch#antigravity).
- A new harness states its transport, how it reads back the model, and which vendor field names its
  error kind; with no such field, the kind is `AGENT_CRASH`.
