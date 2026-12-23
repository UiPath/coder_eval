# 0007. The turn's process lifecycle: deadline, stop, kill and interrupt

## Context

A turn is a vendor CLI or SDK process that the kernel must start, bound and end. A process that
outlives its turn runs into the next turn, into the grade and past the run. A wait that nothing
bounds holds a replicate open for ever. A kill that comes late can reach a process that took a
recycled pid or group id. An interrupted run must still preserve its workspace and stop its
environment.

## Decision

- <a id="deadline-runner-state-not"></a>**The deadline is runner state, not an exception.** The
  deadline watcher sets `timed_out` and starts the kill; `TIMEOUT` comes from that flag. A deadline
  that expires after any other runner kill started sets nothing and writes no line. An exception, an
  `error` turn end or a non-zero exit that follows a deliberate kill is information, not a crash:
  the kill keeps the outcome that asked for it.
- <a id="task-deadline-bounds-agent"></a>**The task deadline bounds the agent's work, from the first
  turn.** `TurnRunner.run_turn` arms `task_timeout_s` at its first attempt, so a long build or
  `pre_run` leaves the agent its full budget.
- <a id="one-kill-per-attempt"></a>**One kill per attempt, and the shutdown never raises.**
  `_request_kill` starts at most one kill task, so a deadline, a stop and a decode failure that come
  together signal the child once. A shutdown step that fails is logged and the turn still finalizes.
- <a id="reap-sigint-then-sigkill"></a>**The reap is SIGINT, then SIGKILL to the group, with two
  budgets.** SIGKILL is not a fallback: a `&` child ignores SIGINT and outlives its leader. The
  budgets stay separate, because a harness that handles SIGINT needs time to flush.
- <a id="cli-arm-kills-group"></a>**A turn ends at its leader's exit, and the group is killed
  then.** `Process.exited()` resolves as soon as the leader exits, also while a child holds its
  pipes, so a finished turn does not wait for the deadline. No group kill comes later than the
  observed exit: once the group is empty, a new process can take the id.
- <a id="budget-stop-ends-attempt"></a>**A budget stop ends the attempt on any line; another stop
  only when it cut something short.** A latched `TOKEN_BUDGET` or `COST_BUDGET` counts also when it
  latched on the line that ended the turn, or on the closing facts of `Harness.finish`
  (arch#turn-runner). An early-stop criterion or a tool-call cap latched on the last fact cut
  nothing short, and the turn stays `COMPLETED` with its own grade.
- <a id="launch-never-started-configuration"></a>**A launch that never started is a configuration
  error.** A `launch()` that raises, and a drive that fails before a process exists or before the
  adapter got its turn request, record `AGENT_CONFIG_ERROR`, not `AGENT_CRASH`, so it is refused at
  once and not retried into the same failure.
- <a id="clean-exit-before-turn"></a>**A clean exit before the turn end is a crash.** An attempt
  that launched, wrote something, exited 0 and got no `TurnEnded` from `decode` or `finish` is
  `CRASHED`, `AGENT_CRASH`, `TRUNCATED_STREAM_REASON`. Only the verdict after `finish` applies the
  rule, because a harness can report the end from `finish`.
- <a id="cleanup-runs-end-under"></a>**A cleanup runs to its end under
  `kernel/cancel.py::finished`.** `finished(work)` waits for the work through every cancel of its
  caller, then raises the cancel once. It runs the replicate's finalize (preserve the workspace,
  stop the environment), the grade environment's cleanups and the attempt's shutdown.
- <a id="first-ctrl-c-cancels"></a>**The first Ctrl-C cancels; a second during a cleanup is ignored
  once.** Any other SIGINT ends the process. `cli/interrupts.py::run_async` installs its own Python
  SIGINT handler, not `loop.add_signal_handler`, because a loop busy in a synchronous step would not
  see a third Ctrl-C.

## Alternatives rejected

- **The deadline as an exception (`asyncio.timeout`).** The exception that reaches the caller
  depends on the task structure, so an outcome read from it differs by harness.
- **The task deadline armed at `open()`.** A slow build turns an agent's turn into `TIMEOUT`.
- **A turn that ends when both pipes reach EOF.** A child that inherits stdout keeps the pipe open,
  so a finished turn waits for the child or ends `TIMEOUT`.
- **A second Ctrl-C that ends everything at once.** It can leave a half-moved workspace and a live
  container.

## Consequences

- A kill-path change keeps every await bounded: no change may add a wait that the interrupt, reap or
  kill-grace budget does not cap.
- The golden replays cannot see the truncation rule; the fake-CLI runner tests hold it.
