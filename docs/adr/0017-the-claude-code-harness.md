# 0017. The Claude Code harness

## Context

`claude-code` is the harness that most tasks and the agent judge run, an `AdapterHarness` in
`harnesses/coder_eval_claude` (ADR 0021). The CLI must run inside the environment, and the stream
must hold the CLI's own lines so that a replay needs no SDK. The stream repeats a message's input
snapshot on each emission, and the vendor's errors arrive as lines, not as exit codes. The mechanics
are in arch#claude-code.

## Decision

- <a id="sdk-runs-replicate-s"></a>**The SDK runs in the replicate's adapter, and the adapter spawns
  the CLI.** The adapter runs `ClaudeSDKClient` over its own `CliTransport`, which writes every line
  in both directions and the CLI's stderr, so the host stores every line before anything decodes it.
  The host imports no SDK.
- <a id="argv-sdk-s-own"></a>**The argv is the SDK's own, read at one pinned version.**
  `adapter.py::argv_of` calls the private `_build_command()` on the options that the client runs. A
  private read is safe only at `PINNED_SDK_VERSION`, so `ClaudeHarness.pinned` makes `plan` refuse
  another installed version.
- <a id="sdk-transport-s-contract"></a>**The transport keeps the version probe, `resume=` and the
  SDK's close, and reproduces nothing else.** The close gives the CLI `interrupt_seconds` to exit on
  the EOF, so that it saves its session for the next turn's resume, then signals its group. The stop
  is SIGINT then SIGKILL to the group, not the control protocol's `interrupt()`. On Windows both
  are one tree kill (ADR 0007#windows-interrupt-kills-tree).
- <a id="overlay-what-launch-adds"></a>**The overlay is what the launch adds; a credential in it
  goes by value.** Its credential-named entries travel in the adapter's `credentials` message (ADR
  0021#credentials-on-stdin-after-ready). A credential never reaches the options, the argv, a log
  line or a record.
- <a id="background-tasks-off"></a>**Background tasks are off.** The runner ends a turn at the
  `result` line, so a background sub-agent or command is cut off, or runs on while the turn is
  graded. `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` keeps that work in the turn. `Monitor` runs its
  command in the background whatever that variable says, so the launch denies it on every turn,
  as it denies `ToolSearch` (`launch.py::ALWAYS_DENIED`).
- <a id="denylist-names-what-coder"></a>**The denylist names what coder-eval sets itself.** Each
  member of `FRAMEWORK_OWNED_SDK_FIELDS` is a top-level field, a transport, lifecycle or session
  knob, a budget that the kernel enforces, a code-injection surface, or `forward_subagent_text`,
  which changes what the stream carries. `hooks` is in it: a callable cannot cross into the
  adapter's process. `ClaudeHarness.preflight` refuses a key that the pinned SDK has no field for
  (`contract.py::SDK_OPTION_FIELDS`).
- <a id="allowed-tools-restricts-pre"></a>**`allowed_tools` restricts and pre-approves.** The launch
  derives `--tools` from it (`launch.py::offered_tools`), so the CLI offers exactly the listed
  built-in tools, as the other harnesses do. A task that stages skills on a list without `Skill` is
  refused at `plan`.
- <a id="search-tools-always-approved"></a>**With no built-in tool restricted, the launch pre-approves
  `Glob(./**)` and `Grep(./**)`.** The pinned CLI offers both tools only when `--allowedTools` names
  them; without them an agent on the CLI's own set has no search tool, and a criterion on
  `tool_name: Grep` passes without a test. The rule approves a search inside the working directory,
  which is the workspace. Under `default` or `acceptEdits` the CLI refuses a search of a path
  outside it, as it refuses a `Read` there; under `bypassPermissions` every path is approved.
  The launch sends no `--tools` then, so the CLI keeps its own set; a denied name stays denied,
  because the CLI's deny wins. The agent judge with no built-in list gets both rules too.
- <a id="emission-buffered-until-message"></a>**An emission is buffered until its message settles,
  and a message's tokens are booked once.** Several `assistant` lines share a `message.id` and
  repeat its input snapshot, so `ClaudeDecoder` books the input on the first emission and splits the
  delta's output by content length. An announced message waits for its own delta, because a fast
  in-process tool's `user` line comes first. A `compact_boundary` line is a compaction
  (ADR 0005#compaction-is-system-step) that settles only its thread's unannounced message.
- <a id="line-no-usage-object"></a>**A line with no usage object books a measured zero for `output`
  and `uncached_input`; an omitted bucket stays unmeasured.** The reducer refuses a main-thread
  generation whose `output` or `uncached_input` is `None`, which loses the turn; the `result` total
  reconciles the zeros.
- <a id="turn-total-comes-modelusage"></a>**The turn total and the native cost come from
  `modelUsage`.** It is the only cumulative figure that the CLI reports, and it covers the sub-agent
  use that the stream under-reports. On the `result` line, each thread's last message that
  `message_start` announced and no `message_delta` settled is added at its `message_start` usage, a
  lower bound; the turn then sends no `CostReported`, and the card prices the turn.
- <a id="resumed-session-books-only"></a>**A resumed session books only the turn's own share.** A
  resumed CLI restores its session's running totals, so the decoder subtracts the previous `result`
  line of the same `session_id`, compared on the lines because a replay reads only stored lines.
- <a id="error-kind-comes-result"></a>**The error kind comes from the `result` line's structure.** A
  bad model id is a `result` with `subtype: "success"`, `is_error: true` and `api_error_status:
  404`. The `error` code of the attempt's last `is_api_error_message` line wins over the status,
  because the API sends a billing refusal, and Bedrock an unknown model id (`model_not_found`), as
  a 400; a code that names no kind leaves the status to decide. `error_max_turns` and
  `error_max_budget_usd` are caps that the SDK enforced and raise no `HarnessError`.
- <a id="synthetic-message-no-model-turn"></a>**A message the CLI writes itself starts no model
  turn.** The CLI gives such a message, an API error among them, the model `<synthetic>`
  (`lines.SYNTHETIC_MODEL`). The decoder emits no `ModelTurnStarted` for it, so a refused request
  that the kernel retries does not count toward `run_limits.max_turns`, and the cap does not hide
  the error. Its trajectory step keeps the model name.
- <a id="third-authentication-failed-retry"></a>**The third `authentication_failed` retry of one
  request ends the attempt.** At `lines.AUTH_RETRY_LIMIT` the decoder emits an `AGENT_AUTH_ERROR`
  with `end_attempt`: the API keeps refusing that key for minutes. It reads the line's own `attempt`
  number, so recovered 401s of separate requests never add up.
- <a id="claude-found-on-path"></a>**The adapter runs the `claude` it finds on PATH, on
  every OS; on Windows it must be an `.exe`.** The version probe and the turn use the same binary,
  because both resolve `claude` on the same PATH. A host that has only the `claude-agent-sdk` wheel
  puts `claude_agent_sdk/_bundled/claude` on PATH itself. On Windows the argv carries JSON, which
  holds `"`, so npm's `claude.cmd` is refused (ADR 0010#windows-program-found-on), as the SDK itself
  refuses it; the SDK wheel's `_bundled/claude.exe` or the native installer's `claude.exe` runs.
- <a id="root-host-needs-is-sandbox"></a>**A host turn as root under `bypassPermissions` launches
  only when the kind's settings hold `IS_SANDBOX` exactly `1` or a `CLAUDE_CODE_BUBBLEWRAP` of `1`,
  `true`, `yes` or `on` (any case, stripped); otherwise the first turn fails with a message that
  names `IS_SANDBOX=1` and `acceptEdits`.** The harness never sets either name for a host turn,
  because each is the operator's statement that the host is a sandbox. The launch reads the real
  uid and both values as the CLI's root check reads them, because a turn that the check refuses
  ends as a crash.

## Alternatives rejected

- **The 0.12.7 list as the default `allowed_tools`.** It restricts every run to seven tools and drops
  `Task` and `WebFetch`.
- **The SDK's own `SubprocessCLITransport`.** It writes no `stdin` line, so the stored stream loses
  the prompts and the control requests.
- **The pin checked only in the adapter.** A drift then crashes every turn and its retries.
- **`result.usage` as the turn total.** It under-reports the cache-read cascade and the sub-agents.
- **`CLAUDE_CODE_MAX_RETRIES`.** It also caps the CLI's useful 429 and 529 retries.
- **The bare names `Glob` and `Grep` as the pre-approval.** They approve every path, so under
  `acceptEdits` an agent on the local driver can search host files that a `Read` cannot open.
- **A fallback to the SDK's bundled CLI when `claude` is not on PATH.** It silently changes which
  binary runs, and the probe and the turn could then disagree.
- **The root-host refusal at `plan`.** `preflight` runs with no environment, so it cannot know the
  driver's host uid without an SPI change.

## Consequences

- A bump of `claude-agent-sdk` re-verifies `_build_command`, edits `PINNED_SDK_VERSION`,
  `SDK_OPTION_FIELDS` and the images' version arguments.
- A new SDK option that changes what the stream carries, or a session knob, joins
  `FRAMEWORK_OWNED_SDK_FIELDS` in the bump's change.
- A change of the decoder's accounting changes the recorded streams' goldens, not a live run.
