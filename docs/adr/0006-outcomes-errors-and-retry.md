# 0006. Outcomes, error kinds and retry

## Context

An attempt ends in one of a small set of ways, and every layer names that end with the same word. A
failure must also say what failed and whose fault it is, so that a flaky provider does not lower the
measured quality of an agent. Only a harness decoder knows its vendor's errors, and only the host
knows what an attempt did to the workspace and how much of the retry budget is spent.

## Decision

- <a id="outcome-subsets-nested-literal"></a>**`Outcome` is the one vocabulary, and its subsets are
  nested `Literal` aliases.** `BudgetOutcome` ⊂ `StopOutcome` ⊂ `AttemptOutcome` ⊂ `Outcome`, each
  member spelled once. The aliases are plain assignments, not PEP 695 `type` statements, so
  `get_args` sees the members and the totality asserts read them.
- <a id="status-derived-one-function"></a>**Status is derived by one function, and an execution fact
  outranks a verdict.** `schema/status.py::status(execution, grades)` holds the only table: a crash,
  a timeout, a build failure, a plan refusal or a budget is its own status whatever the grade says,
  because a re-grade must never turn such a run into a pass. Resume never reads a stored final status.
- <a id="value-strings-contract"></a>**The value strings are a contract.** The values of
  `FinalStatus`, `ErrorCategory`, `Outcome` and `DialogStopReason` do not change, because the
  records and the Evalboard read them. `ErrorCategory` does not shrink, so a 0.12.7 record still
  reads.
- <a id="error-classified-structure-never"></a>**An error is classified from structure, never from a
  message.** A decoder names the kind from a structured field of the vendor's output (a status, an
  error code, an error type). An HTTP status maps through `kernel/errors.py::kind_for_http_status`;
  a status the table does not name, a 5xx included, and a vendor that gives no structured field get
  `AGENT_CRASH`. A structured field whose only meaning is that a delivery to the vendor's backend
  failed gets `AGENT_API_ERROR`, whose boundary is `provider`; a status is not such a field.
- <a id="decoder-names-kind-host"></a>**A decoder names the kind; the host decides the retry.** A
  decoder never answers whether another attempt follows. `kernel/retry.py::decide_retry` decides
  that on the host.
- <a id="decoder-knows-child-will"></a>**A decoder that knows the child will not recover ends the
  attempt.** After it sets `HarnessError.end_attempt`, the decoder emits no later `HarnessError` in
  that attempt, so the error that the child writes on the interrupt cannot replace the kind.
- <a id="provider-error-harness-retried"></a>**A provider error that the harness retried by itself
  is a `ProviderRetried` fact.** It is never a `HarnessError`: the turn goes on, no attempt ends and
  the runner's error kind does not change.
- <a id="only-crash-carries-decoded"></a>**Only a crash carries the decoded kind.** A timeout or a
  budget stop keeps its outcome category and the `agent` boundary, because the runner ended the turn
  on purpose. An unenforceable cost cap has its own kind (ADR
  0008#unenforceable-has-committed-half).
- <a id="every-error-names-boundary"></a>**Every error names its boundary, and the boundary follows
  the category.** `kernel/errors.py::BOUNDARY_FOR_CATEGORY` gives the boundary, and an explicit
  `boundary=` wins, because a raise site can know more than the category. After a `CRASHED` outcome
  with an error, an `Environment.healthy()` answer other than `True` sets the boundary to `sandbox`.
  A drive that fails on an `EnvError` sets `sandbox` (a `BuildError` keeps its own boundary), and so
  does a host resource error (`harness/attempt.py::_HOST_RESOURCE_ERRNOS`) before the agent started.
  The category stays the runner's, so the retry table is unchanged.
- <a id="infrastructure-error-leaves-rates"></a>**An infrastructure error leaves the rates.**
  `schema/status.py::report_bucket` puts an `error` row with an infrastructure boundary in
  `infra_error`, which leaves both sides of `pass_rate`. A boundary never takes a verdict out of a
  rate.
- <a id="boundary-none-only-migrated"></a>**A boundary is `None` only on a migrated record.** The
  0.12.7 migrator leaves it `None`, because a guess would be a fabricated measurement and would move
  0.12.7 rows into `infra_error`.
- <a id="retry-needs-attempt-zero"></a>**A retry needs an attempt with zero tool calls.** An attempt
  with side effects finalizes as its outcome, for every kind, `AGENT_RATE_LIMIT` included: a re-run
  prompt on a half-changed workspace measures a different task than the row names. The guard counts
  each call that the attempt saw start or end, on every thread, with any status, so a crash in the
  middle of a call is not retried.
- <a id="retry-table-keyed-kind"></a>**Only a crashed attempt is retried, and only three kinds
  retry.** `TurnRunner.run_turn` asks `decide_retry` only for a `CRASHED` attempt.
  `kernel/retry.py::RETRY_POLICY` has a row for each `AgentErrorCategory` member
  (arch#values-retry). A task's `run_limits.max_turn_retries` caps every row and never raises one:
  `0` means no retry. The test pins the table, because a test derived from the table passes under
  any table. On the record, `ExecutionError.retryable` is true only for a crash whose kind has a
  retry in the table (a crash with no kind is `AGENT_CRASH`), also when the run's retry option or
  the tool-call guard stopped the retry. `retry_delay_seconds` is the `delay_s` of the
  `attempt_started` line of the attempt that ended the phase, and `None` on a first attempt.
- <a id="context-limit-never-retried"></a>**A context-window stop is `AGENT_CONTEXT_LIMIT`, which is
  never retried and is the agent's fault.** The same prompt on the same workspace fills the same
  window, so a retry spends money for the same result. Its boundary is `agent`, as for a timeout and
  a budget stop, so the row stays in the rates.

## Alternatives rejected

- **A string classifier over the error message.** A reworded vendor message would change the retry
  policy of a paid run.
- **A `retryable` flag on `HarnessError`.** A decoder cannot see the tool calls of the attempt or
  the budget spent.
- **A stored `final_status` beside its facts.** A re-grade or a resume can leave the row
  inconsistent with its facts.
- **An infrastructure error in the denominator of the rates.** A flaky provider would lower the
  measured quality of an agent.

## Consequences

- A new `Outcome`, `ErrorCategory` or `FinalStatus` member fails at import until each total table
  classifies it, and a new agent kind fails until `RETRY_POLICY` has its row.
