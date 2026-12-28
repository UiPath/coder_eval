# 0013. Criteria

## Context

A criterion result is a verdict about the agent. A checker reads what the agent left and what the
task author wrote, and a fault on either side must land on that side. ADR 0031 holds the judges.

## Decision

- <a id="criterion-does-not-turn"></a>**A criterion does not turn a task defect, or an environment
  that did not answer, into an agent verdict.** It escalates, and the row stays ungraded. A
  reference that does not parse escalates; an agent file that does not parse, or a fault the agent
  caused, is the agent's 0.0. An `llm_judge` with no reachable transport is an environment that did
  not answer, so it escalates.
- <a id="result-not-ordinary-score"></a>**A result that is not an ordinary score is one of four
  kinds, and none of them passes.** `error_result` and `scored_zero` are a result the checker could
  not measure: they carry 0.0 and fail also at a `pass_threshold` of 0.0. `unrunnable` has an
  `Unmeasured` score and fails. `not_evaluated` (`passed=None`) leaves the score and the gates.
- <a id="criterion-that-cannot-fail"></a>**A criterion that cannot fail is refused at load, or
  warned about where the corpus sets it.** An empty string in `file_contains` or `file_check`
  `includes` or `excludes`, and `cli_called` with `min_count: 0` and no `max_count`, score the same
  for every agent, and the model refuses them, on a dataset row too. `command_executed` with
  `min_count: 0` and no `max_count` is as vacuous, but the corpus sets it, so `plan` warns about it
  (arch#contract-design-keeps).
- <a id="all-gate-fails-no"></a>**The `all` gate fails when no gating result was decided.** A task
  with no criterion, or with only `weight: 0` criteria, fails.
- <a id="armed-gate-counts-decided"></a>**The armed gate counts a decided result as a pass or a
  fail.** Each decided armed result counts 1.0 or 0.0 before it is weighted, so a fractional score
  cannot clear a gate that its criterion failed. With no decided armed result the gate fails.
- <a id="live-verdict-decides-trajectory"></a>**A live verdict decides from the trajectory alone,
  through its checker's matcher, and never changes its answer.** The monitor latches the first
  decision, so a verdict that flips corrupts the stop; the shared matcher keeps the live count and
  the final score in agreement.
- <a id="skill-engagement-unless-refused"></a>**A skill call engages its skill unless its result is
  `permission_denied`.** A call with a `success`, `error` or `unknown` result, or with no result,
  engages, and the live verdict and the final grade use this one rule
  (`grading/trajectory.py::engaged_skill_names`). A refused call read no skill file; a shell command
  that reads the skill and then exits non-zero did read it. On the Codex gpt-6-luna activation run,
  this rule passes 56 more positive rows than a rule that also refused `error` calls, and changes no
  negative row.
- <a id="armed-pass-capable-command"></a>**An armed `command_executed` that can pass live counts
  only successful calls.** Else a crashed call counts, the live pass fires, and the armed gate
  reports SUCCESS without the unarmed criteria. Unset, `require_success` defaults to true there; an
  explicit `false` is refused. The rule is on the model, so it holds on every task and dataset row.
- <a id="armed-fail-capable-threshold"></a>**An armed criterion that can fail-stop needs a
  `pass_threshold` above 0.** The armed gate counts a result as passed when its score meets its own
  threshold, so at 0 a criterion that ended the run on a live fail or an expired `decide_within`
  still counts as passed, and the row reports SUCCESS. The refusal is on the model, so it fires on
  every task and dataset row. A pass-only armed criterion at 0 is accepted: a pass-stop scores it
  1.0.
- <a id="command-pattern-searches-command"></a>**A `command_pattern` searches the command of a shell
  call, and another call's JSON parameters only when `tool_name` names that tool.** A shell call is
  a `Bash` call or any call with a `command` parameter. A Write body, a Grep pattern or a TodoWrite
  item that names a command did not run it, so it must not count for a pass or trip a `max_count: 0`
  guard. `tool_name` names one tool or a list, so that one criterion counts one act that two
  harnesses do with different tools; a call of a tool it does not name never counts. A call with no
  text never matches and is never excluded.
- <a id="match-on-simple-commands"></a>**`match_on: simple_commands` matches each simple command a
  shell call runs; the default `command_text` matches the command text once per call.** A heredoc
  body, an `echo` string or a comment names a command that did not run, and an anchored guard misses
  a command after `cd x &&`, `timeout 60` or `;`. It is opt-in, so that no 0.12.7 suite changes
  verdict, and it is the recommended mode for a `max_count: 0` guard.
- <a id="unreadable-recorder-log-unusable"></a>**An unreadable recorder log is unusable evidence.**
  `cli_called` refuses to score while a failure is unrecovered: a gating 0.0 that names the read
  failure. Writing nothing would lose the calls, and a `max_count: 0` guard would score 1.0 on
  missing evidence.
- <a id="entry-declares-read-only"></a>**An entry declares `read_only`; the default is not
  read-only.** The detached-grading consent gate lists every criterion that is not `read_only`, so a
  new type stays listed until its author sets the flag: the safe direction.
- <a id="run-command-read-only-opts"></a>**A `run_command` with `read_only: true` also runs as a
  diagnostic after an execution fact, and its result goes to `Grade.diagnostics`, never to the
  score** (ADR 0015#after-execution-fact-nothing). The task author declares it, and nothing checks
  it, because no check can decide that a shell command is pure.
- <a id="grader-says-it-could-not-grade"></a>**A `run_command` may reserve one exit code, its
  `ungraded_exit_code`, for "I could not grade"**: an expired login or a service that is down. The row
  then stays ungraded, as after a judge outage. In a check between turns, the dialog ends as a crash.
  It is opt-in, because an agent that chooses the code could take a failed row out of the pass rate.
  So the author sets it only for a trusted tool that does not pass on the exit code of the agent's
  code, and whose choice depends on nothing that the agent can write. Load refuses 1 and 2, which a
  crash gives, and weight 0: an informational command must not remove the verdict.
- <a id="reference-comparison-two-scorers"></a>**`reference_comparison` scores with `ast` or
  `token`.** 0.12.7's `complexity` method is not kept: its formula gives an empty file 0.8 and
  code identical to the reference 0.47, so it passes absent work and fails a perfect copy.
- <a id="system-one-judge-not-type"></a>**`system_one_judge` is not a criterion type, so a task that
  uses it fails at `plan`.** It sends the agent's files to an outside service that no `llm_judge`
  route covers. The 0.12.x model holds the endpoint and the key variable as free strings, so a
  detached `evaluate` of a changed record would send a host secret to a host that the record names
  (compare ADR 0009#evaluate-stored-plan-refuses).

## Alternatives rejected

- **Score a task defect as the agent's 0.0.** A correct agent fails, or passes on a broken
  reference.
- **An empty gate passes.** A row passes with nothing checked.
- **Repair the `complexity` formula.** No task uses the method, and a repaired score is a new
  scorer with no baseline to compare against.
- **A per-instance `read_only` on every criterion type.** A judge is neither deterministic nor
  free, so only the type whose safety depends on its author gets the flag.
- **A marker on stdout, or a default code, for "I could not grade".** The agent's code can print a
  marker, and a default code changes what an existing task scores.
- **A warning on the form of a command that has an `ungraded_exit_code`.** It misses commands, and
  an ungraded row is visible: the run exits 1.
- **Port the 0.12.x `system_one_judge` now.** It is a large criterion that no task uses.

## Consequences

- A new live-observable type ships its verdict and cases on its entry; R08 fails a type without
  them.
- A new checker that reads task-authored material says for each failure which side it falls on.
