# 0005. Facts, the reducer and the monitor

## Context

A harness reads the raw lines of a vendor CLI or SDK. The kernel turns them into one ATIF+
trajectory, one turn entry per attempt, and the stop decisions. Two copies of that fold can
disagree, and the record and the cap price one attempt two ways. A replay of the stored stream must
give the same trajectory and the same stops.

## Decision

- <a id="decoder-turns-line-facts"></a>**A decoder turns a line into facts; one reducer folds
  them.** A decoder is a pure function of its line (R10), and no `Fact` carries a clock, a cost or
  an I/O handle. `TurnReducer` is the one fold of the facts into ATIF+ steps and turn entries, so a
  timing or pricing defect has one place to live.
- <a id="sub-agent-generation-flat"></a>**A sub-agent generation is a flat agent step.** It is an
  agent step with `thread_id` and `parent_tool_call_id` set, not an ATIF `subagent_trajectories`
  entry. `migrate` and the reducer share the step builders in `schema/records/steps.py`.
- <a id="compaction-is-system-step"></a>**A compaction is a system step where it happened.** A
  harness's context compaction is a `ContextCompacted` fact, and the reducer appends an ATIF system
  step with the ATIF RFC's `extra.context_management` (`type: compaction`, `boundary: replace`) in
  its place. It is not an agent step, so no count of agent steps, tool calls or turns moves, and the
  empty-turn rule does not count it; `final_metrics.total_steps` counts it.
- <a id="one-module-computes-durations"></a>**`kernel/timing.py` is the one place a duration is
  computed.** Every other module asks it (R05), so no harness subtracts its own tool time.
  `elapsed_ms` is signed and never clamps. A span set is measured by its union, never its sum.
- <a id="window-opens-where-last"></a>**A window opens where the last one on its thread closed.**
  Only the first window of a thread opens at its own `GenerationStarted` stamp. Thus the windows
  tile the turn, and a harness stamp before the previous close cannot book an overlap twice.
- <a id="request-is-two-facts"></a>**A model request is two facts, and the kernel holds the open one.**
  `RequestStarted` says that the main thread sent a request, and `FirstOutputSeen` says that an
  output item started. Under `TURN_CLOCK` the reducer stamps both; under `CLI_EPOCH_MS` the harness
  does. The first output counts, a new generation forgets it, and the next main-thread
  `GenerationEnded` takes the pair. The wait is a value beside the four time buckets, not a part of
  them. It includes the retries that the harness makes inside the request.
- <a id="usage-delta-names-buckets"></a>**A usage delta names its buckets under a `GENERATION` or
  `STEP` contract.** While the turn runs, a delta that names no bucket raises `ReducerError` and
  crashes the turn, and a task author cannot switch the rule off. The same delta folded from
  `Harness.finish` is unmeasured (R04).
- <a id="end-turn-checks-both"></a>**`end_turn` checks both identities before it commits, and closes
  the attempt even when it raises.** A rejected entry is dropped with its steps, because every later
  turn would raise again. A raise while a line is folded fails the attempt with `AGENT_CRASH`; a
  raise from `end_turn` gives `CRASHED` with no entry, so its usage reaches no budget.
- <a id="sub-agent-usage-counts"></a>**Sub-agent usage counts; a sub-agent tool does not.** A nested
  generation's usage counts in the budgets, because the harness billed it. A nested tool never
  enters the tool spans or the tool-call cap: the call that spawned the thread covers that interval.
- <a id="runner-polls-latch-once"></a>**The stream holds the stop before the end.** A latched stop
  writes `stop_requested` (and, for a budget, `budget_latched`) before the attempt's
  `attempt_ended`, so the outcome is a pure function of the stream and a replay reads the same
  outcome. The latch never clears.
- <a id="completed-attempt-wrote-nothing"></a>**A completed attempt that wrote nothing is crashed.**
  A `COMPLETED` attempt with no inner turn, tool, text, generation or usage ends `CRASHED` with
  `EMPTY_TURN_REASON`. Every other outcome is exempt, and so is a contract whose `empty_turn_exempt`
  is set.
- <a id="monitor-built-reducer"></a>**The monitor is built on the reducer and keeps only counters
  and latches.** Usage and cost come from `close.attempt_cost`, the one call that also prices the
  entry, so the record and the cap cannot answer differently. An exception in a criterion disarms
  the criteria only; the caps and the budgets never disarm.
- <a id="both-caps-count-per"></a>**Both caps count per task.** `begin_attempt()` resets neither the
  model-turn count nor the tool-call count, so a retry and each dialog exchange spend one allowance,
  as `run_limits.max_turns` and `max_tool_calls` say ("across the whole task").
- <a id="armed-criteria-evaluated-resolved"></a>**Armed criteria are evaluated on a resolved tool
  end and on the turn end, nowhere else.** A call that the harness has not finished is not in the
  trajectory that the kernel hands a live verdict. `snapshot()` places each resolved call as
  `end_turn` will, so an early-stop criterion can fire on the call that triggers it.

## Alternatives rejected

- **A clamp inside `elapsed_ms`.** Only the caller knows whether a negative interval is a measured
  zero or a defect.
- **ATIF `subagent_trajectories` as the stored shape.** An embedded sub-trajectory can be a view.
- **The request's stamps as fields of `GenerationEnded`.** Under `TURN_CLOCK` the kernel stamps a fact
  when it arrives, so a stamp of an earlier moment cannot ride on the fact that ends the generation.
- **A compaction as a count on the turn entry.** An ATIF reader would not see where the context was
  replaced; the RFC and Harbor's own producers write a system step.
- **Book a measured zero for a delta that names no bucket.** It fabricates a measurement (R04).
- **Restart the model-turn count on each retry, as the Claude CLI's `--max-turns` does.** A retry
  then buys more turns than the task allows.

## Consequences

- A change to how the reducer folds or prices an attempt changes the record and the cap together.
- A decoder that stops reporting a bucket under a `GENERATION` or `STEP` contract crashes the live
  turn.
- A change to a step builder changes the shape that `migrate` and the reducer build.
