# 0017. The Claude Code harness

## Context

`claude-code` is the harness that most tasks and the agent judge run, an `AdapterHarness` in
`harnesses/coder_eval_claude` (ADR 0021). The CLI must run inside the environment, and the stream
must hold the CLI's own lines so that a replay needs no SDK. The stream repeats a message's input
snapshot on each emission, and the vendor's errors arrive as lines, not as exit codes. The
docstrings of `coder_eval_claude` (`decode.py`, `lines.py` and `launch.py`) hold the mechanics.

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
  is SIGINT then SIGKILL to the group (on Windows one tree kill, ADR
  0027#windows-interrupt-kills-tree), not the control protocol's `interrupt()`.
- <a id="background-tasks-off"></a>**Background tasks are off.** The runner ends a turn at the
  `result` line, so a background sub-agent or command is cut off, or runs on while the turn is
  graded. `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` keeps that work in the turn, and the launch
  denies `Monitor`, which ignores that variable (`launch.py::ALWAYS_DENIED`).
- <a id="denylist-names-what-coder"></a>**The denylist names what coder-eval sets itself.**
  `sdk_options` refuses each member of `FRAMEWORK_OWNED_SDK_FIELDS`: a field that coder-eval sets,
  withholds or enforces, or that only the SDK's own transport reads, which the adapter replaces.
  `ClaudeHarness.preflight` refuses a key that the pinned SDK has no field for
  (`contract.py::SDK_OPTION_FIELDS`).
- <a id="allowed-tools-restricts-pre"></a>**`allowed_tools` restricts and pre-approves.** The launch
  derives `--tools` from it (`launch.py::offered_tools`), so the CLI offers exactly the listed
  built-in tools, as the other harnesses do. A list of only `mcp__` names offers no built-in tool
  (`--tools=`). A task that stages skills on a list without `Skill`, or with `Skill` in
  `disallowed_tools`, is refused at `plan`.
- <a id="search-tools-always-approved"></a>**With no built-in tool restricted, the launch
  pre-approves `Glob(./**)` and `Grep(./**)`.** The pinned CLI offers both tools only when
  `--allowedTools` names them; without them an agent on the CLI's own set has no search tool, and a
  criterion on `tool_name: Grep` passes without a test. The rule approves a search inside the
  working directory, which is the workspace (`launch.py::SEARCH_RULES`).
- <a id="emission-buffered-until-message"></a>**An emission is buffered until its message settles,
  and a message's tokens are booked once.** Several `assistant` lines share a `message.id` and
  repeat its input snapshot, so `ClaudeDecoder` books the input on the first emission and splits the
  delta's output by content length.
- <a id="turn-total-comes-modelusage"></a>**The turn total and the native cost come from
  `modelUsage`.** It is the only cumulative figure that the CLI reports, and it covers the sub-agent
  use that the stream under-reports. The native cost is the sum of the `costUSD` values only when
  each model that burned tokens in the turn prices itself; else it is `total_cost_usd`. A turn with
  an aborted message sends no cost, and the card prices it (`decode.py::ClaudeDecoder`).
- <a id="synthetic-message-no-model-turn"></a>**A line that no model generated starts no model
  turn.** The CLI gives a message that it writes itself, an API error among them, the model
  `<synthetic>` (`lines.SYNTHETIC_MODEL`), and the decoder emits no `ModelTurnStarted` for it. So a
  refused request that the kernel retries does not count toward `run_limits.max_turns`, and the cap
  does not hide the error.
- <a id="third-authentication-failed-retry"></a>**The third `authentication_failed` retry of one
  request ends the attempt.** At `lines.AUTH_RETRY_LIMIT` the decoder emits an `AGENT_AUTH_ERROR`
  with `end_attempt`: the API keeps refusing that key for minutes. It reads the line's own `attempt`
  number, so recovered 401s of separate requests never add up.
- <a id="claude-found-on-path"></a>**The adapter runs the `claude` it finds on PATH, on every OS; on
  Windows it must be an `.exe`** (ADR 0027#windows-program-found-on). The version probe and the turn
  use the same binary, because both resolve `claude` on the same PATH. A host that has only the
  `claude-agent-sdk` wheel puts `claude_agent_sdk/_bundled/claude` on PATH itself.
- <a id="root-host-needs-is-sandbox"></a>**A host turn as root under `bypassPermissions` launches
  only when `IS_SANDBOX` or `CLAUDE_CODE_BUBBLEWRAP`, in the kind's settings, says that the host is
  a sandbox.** `launch.py::root_host_refusal` reads the real uid and both values as the CLI's root
  check reads them, because a turn that the check refuses ends as a crash. The harness never sets
  either name for a host turn, because each is the operator's statement.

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
