# 0021. The session adapter

## Context

Three harnesses are driven by a vendor Python SDK: Codex (`openai-codex`), Antigravity
(`google-antigravity`) and Claude Code (`claude-agent-sdk`). The host runs every replicate of a run
on one event loop, so a synchronous call inside a vendor SDK on that loop stops every replicate, and
no turn budget can fire while it waits. An SDK in the host process also runs with the host user's
files and environment.

## Decision

- <a id="one-adapter-per-replicate"></a>**Every SDK harness runs its vendor SDK in one adapter
  process per replicate, in the environment.** The adapter runs as the agent's uid on both drivers,
  is spawned through `Environment.exec_stream` as a CLI is, and serves every turn of its replicate;
  the host never imports a vendor SDK. `coder_eval_adapter` imports the standard library only,
  because coder-eval code in the agent's environment lowers the grading boundary. `TurnRunner` owns
  the adapter, and its start is outside the turn budget, so the task deadline runs during the start.
- <a id="protocol-host-checks-control-lines"></a>**The protocol is JSON lines, and the host checks
  every control line.** A line that the protocol does not allow is a protocol error
  (`harness/adapter_process.py::AdapterProcess`). A turn ends only when its `turn_end` and its
  stderr end mark both arrive, so the turn's stderr is complete.
- <a id="launcher-undumpable-first"></a>**The launcher makes the adapter non-dumpable before
  anything else runs.** On Linux `prctl(PR_SET_DUMPABLE, 0)` is its first statement, so another
  process of the agent's uid cannot trace the adapter or read its `/proc` files once credentials
  arrive; a failure exits 1.
- <a id="credentials-on-stdin-after-ready"></a>**Credentials go on stdin after `ready`, in one
  `credentials` message.** They are never in the spawn environment, a turn request or a stored line,
  because a process of the agent's uid that starts before the adapter can read a spawn environment.
  ADR 0009#agent-gets-one-credential selects the credential. On `driver: tempdir` a key that the
  host exports is in the spawn environment all the same: there the isolation is best effort
  (`SECURITY.md`).
- <a id="changed-credential-restarts-adapter"></a>**An attempt whose credentials differ from the
  live adapter's retires it, and a new adapter starts.** The adapter reads the `credentials` message
  once, at its start, so a new value otherwise never reaches the vendor binary. That end is
  deliberate, so it is no crash and spends no retry (ADR 0006#retry-needs-attempt-zero).
- <a id="stop-line-failure-retires"></a>**A stop is a `stop` line; a runner failure retires the
  adapter.** The host never signals a kept adapter. A SIGINT or SIGTERM during a turn ends the turn
  `error`, because any process of the agent's uid can send one. The `stop` line and a matching
  `turn_end` within `interrupt_seconds` keep the adapter; else the host SIGKILLs its group (on
  Windows, kills its tree), sweeps the environment, and the next attempt starts a new one. No
  `turn_end`, an `error` or `stuck` result or a protocol error retires the adapter as `AGENT_CRASH`;
  a provider error with a clean `turn_end` keeps it. A failed start (`session.START_LIMIT_SECONDS`)
  is tried once more; then every later attempt of the replicate fails at once as `AGENT_CRASH`.
- <a id="host-keeps-every-decision"></a>**The host keeps every decision; the adapter only runs the
  SDK.** The decoder, the monitor, the caps, the early stop and the deadline run on the host. For
  each `InProcessTool` the adapter hosts a proxy; the host runs the handler. A handler still running
  when its turn ends is cancelled, so no handler changes host state during a later turn.
- <a id="kit-carries-three-sdks"></a>**The kit carries the three SDKs at the plugins' pins, without
  their bundled binaries.** The `credentials` message names the harness's pinned distributions,
  `initialized` reports the installed version of each, and a version that differs or is absent
  refuses the session as `AGENT_CONFIG_ERROR`, which is not retried.
- <a id="adapter-runs-on-windows"></a>**The adapter runs on Windows.** Its `ready` line carries the
  pid only. `coder_eval_adapter/base.py::run` takes signals and reads requests in ways that the
  Proactor loop supports.
- <a id="protocol-writer-never-blocks-loop"></a>**The adapter's two writers, the protocol's and
  stderr's, never block its event loop on a pipe.** Both put their encoded lines on one queue that
  one thread writes in call order, so the stderr end mark goes out before `turn_end`; the process
  flushes the queue, for at most `FLUSH_LIMIT_SECONDS`, before it exits. The SDK reads its WebSocket
  on the same loop, and a blocked loop makes the Antigravity SDK's Go harness close it.

## Alternatives rejected

- **The SDK in the host process, with the known blocking calls patched.** It contains only the calls
  that are known: a new blocking call, a native crash or a global patch stops every replicate.
- **coder-eval's own runner in the container, per session.** It puts coder-eval code in the agent's
  environment, which lowers the grading boundary.
- **The SDK in a child process on the host, per session.** It frees the host loop, but the SDK runs
  with the host user's files and environment.
- **Credentials in the spawn environment.** The probe read the key mostly in the framework's `docker
  exec` wrapper shell, before the adapter's first statement, so `prctl` cannot close that window.
- **A faster host append only.** It narrows the window; a slow disk still stops the SDK.
- **One thread per descriptor.** It loses the end-mark order, and the host waits only
  `END_MARK_SECONDS` (2 s) for the mark after `turn_end`.

## Consequences

- An SDK pin bump changes the plugin's pin and the image ARGs together; the Dockerfile text test and
  the `initialized` check refuse a kit that differs.
- Callables in the Claude options (`hooks`, `can_use_tool`) cannot cross the process boundary, so
  `preflight` refuses them.
- The line queue has no bound, so a host that reads slowly can lose the tail of a stopped turn: the
  backlog row "The host appends `stream.jsonl` once per line"
  ([Defects](../design/backlog.md#defects)).
