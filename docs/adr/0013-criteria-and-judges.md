# 0013. Criteria and the judges

## Context

A criterion result is a verdict about the agent. A checker reads what the agent left and what the
task author wrote, and a fault on either side must land on that side. The judges put agent-authored
text in front of a model, and the agent judge runs Bash over agent-authored files, so a judge's
prompt, environment and verdict path are a trust boundary.

## Decision

- <a id="criterion-does-not-turn"></a>**A criterion does not turn a task defect, or an environment
  that did not answer, into an agent verdict.** It escalates, and the row stays ungraded. A
  reference that does not parse escalates; an agent file that does not parse, or a fault the agent
  caused, is the agent's 0.0. An `llm_judge` with no reachable transport is an environment that
  did not answer, so it escalates: a final grade then appends nothing, and a between-turns check
  ends the dialog as a framework crash.
- <a id="result-not-ordinary-score"></a>**A result that is not an ordinary score is one of four
  kinds, and none of them passes.** `error_result` and `scored_zero` are a result the checker could
  not measure: they carry 0.0 and fail also at a `pass_threshold` of 0.0. `unrunnable` has an
  `Unmeasured` score and fails. `not_evaluated` (`passed=None`) leaves the score and the gates.
- <a id="criterion-that-cannot-fail"></a>**A criterion that cannot fail is refused at load, or
  warned about where the corpus sets it.** An empty string in `file_contains` or `file_check`
  `includes` or `excludes`, and `cli_called` with `min_count: 0` and no `max_count`, score the
  same for every agent, and the model refuses them. The refusal also fires on a dataset row: a
  `null` row value fills as `""`, so `includes: ["${row.expected}"]` with `expected: null` is
  refused at `plan`, naming the row. `command_executed` with `min_count: 0` and no `max_count` is
  as vacuous, but the corpus sets it, so `plan` warns about it (arch#contract-design-keeps).
- <a id="all-gate-fails-no"></a>**The `all` gate fails when no gating result was decided.** A task
  with no criterion, or with only `weight: 0` criteria, fails.
- <a id="armed-gate-counts-decided"></a>**The armed gate counts a decided result as a pass or a
  fail.** Each decided armed result counts 1.0 or 0.0 before it is weighted, so a fractional score
  cannot clear a gate that its criterion failed. With no decided armed result the gate fails.
- <a id="live-verdict-decides-trajectory"></a>**A live verdict decides from the trajectory alone,
  through its checker's matcher, and never changes its answer.** The monitor latches the first
  decision, so a verdict that flips corrupts the stop; the shared matcher keeps the live count and
  the final score in agreement.
- <a id="skill-engagement-unless-failed"></a>**A skill call engages its skill unless its result is
  `error` or `permission_denied`.** A call with a `success` or `unknown` result, or with no result,
  engages, and the live verdict and the final grade use this one rule
  (`grading/trajectory.py::engaged_skill_names`). This keeps the 0.12 count of every call that was
  made, except a failed call. The rule reads the call's result status, not what the call did: a
  shell command that reads the skill and then exits non-zero is a failed call and does not engage.
  An armed `command_executed` counts only successful calls
  ([armed-pass-capable-command](#armed-pass-capable-command)) because the effect of a command needs
  its exit. The rule counts each call that did not fail, also a call whose outcome is unknown,
  such as a call that was stopped before it ran.
  A call that is still open when its attempt ends closes `unknown` only when the attempt closes
  (`kernel/close.py::sweep_orphans`, in `close_attempt`). The live rounds of that attempt read
  `snapshot()`, which holds closed calls only, so the call engages at grading and in the live
  rounds of a later attempt, but never in the live rounds of its own attempt.
- <a id="armed-pass-capable-command"></a>**An armed `command_executed` that can pass live counts
  only successful calls.** Else a crashed call counts, the live pass fires, and the armed gate
  reports SUCCESS without the unarmed criteria. Unset, `require_success` defaults to true there; an
  explicit `false` is refused. The validator sets the value, so it is explicit in every dump of
  the plan, and a plan that held the field unset dumps as before. The rule is on the model, so it holds on every task and dataset
  row.
- <a id="armed-fail-capable-threshold"></a>**An armed criterion that can fail-stop needs a
  `pass_threshold` above 0.** The armed gate counts a result as passed when its score meets its own
  threshold, so at 0 a criterion that ended the run on a live fail or an expired `decide_within`
  still counts as passed, and the row reports SUCCESS. The refusal is on the model, as for
  [armed-pass-capable-command](#armed-pass-capable-command), so it fires on every task and dataset
  row, also when `run_limits.stop_early: false` disarms the run. A pass-only armed criterion at 0 is
  accepted: a pass-stop scores it 1.0.
- <a id="command-pattern-searches-command"></a>**A `command_pattern` searches the command of a
  shell call (a `Bash` call or any call with a `command` parameter). It searches another call's
  JSON parameters only when `tool_name` names that tool. `tool_name` names one tool or a list of
  tools, and a call of a tool it does not name never counts. A call with no text never matches and
  is never excluded.** A Write body, a Grep pattern or a TodoWrite item that names a command did
  not run it, so it must not count for a pass or trip a `max_count: 0` guard. A list lets one
  criterion count one act that two harnesses do with different tools, such as `curl` in `Bash` and
  a `WebFetch` of the same URL.
- <a id="json-boolean-never-number"></a>**A JSON boolean never equals, contains or orders as a
  number in `json_check`, at any depth.** Python's `True == 1` would let `{"enabled": 1}` pass
  `expected: true`.
- <a id="match-on-simple-commands"></a>**`match_on: simple_commands` matches each simple command
  a shell call runs; the default `command_text` matches the command text once per call.** A
  heredoc body, an `echo` string or a comment names a command that did not run, and an anchored
  guard misses a command after `cd x &&`, `timeout 60` or `;`. It is opt-in, so that no 0.12.7
  suite changes verdict. Each matching simple command counts toward `min_count` and `max_count`,
  and `exclude_pattern` skips one simple command, not the call. PowerShell, `cmd` and text that
  does not split fall back to `command_text`, and the details say so; on a fallback an anchored
  pattern anchors at the raw text, not at the command. It is the recommended mode for a
  `max_count: 0` guard.
- <a id="ref-never-fetched"></a>**A `$ref` is never fetched.** A fetch would make the grader send a
  request or read a host file that agent text named.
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
  it, because no check can decide that a shell command is pure. It is not the per-type
  `CriterionEntry.read_only`, so a `run_command` stays on the consent list whatever its flag.
- <a id="agent-text-reaches-judge"></a>**Agent text reaches a judge only inside a fence that it
  cannot close, framed as untrusted data.** `kernel/fence.py::fenced` is the one fence, longer than
  any backtick run in the text. Every agent-authored body is fenced, in the judges and in the
  simulator.
- <a id="verdict-arrives-through-one"></a>**A verdict arrives through one tool, and no valid verdict
  is a 0.0, except an `llm_judge` score outside [0, 1], which is asked for again and then
  unmeasured.** A judge reports only through `submit_verdict`, whose input schema is `JudgeVerdict`.
  Both judges record through `verdict_result`, which scrubs the reference. `JudgeVerdict` refuses a
  score outside [0, 1] and does not clamp it, because a clamp turns a judge error into a pass or a
  fail. `LLMExecutor.check` asks again with a correction line that holds only the refused number,
  up to three attempts in total, and books the usage of every attempt. After a repeat, the
  transcript holds the user message of the last attempt, and the details (or the error, when no
  verdict arrives) name the refused scores and the count of attempts. After three such replies the
  criterion is `unrunnable`: it fails, and its score is unmeasured. The agent judge's verdict tool
  answers the same refusal with "Invalid: … Retry." in the same session, and an invalid last call
  is a 0.0, an out-of-range one too: the agent judge reads files that the agent wrote, so a reply
  that the agent can steer out of range must not take its criterion out of every mean.
- <a id="judge-findings-lower-the-score"></a>**A judge gives one finding for each point that lowers
  the score.** Findings stay optional, and an empty list means that the judge found nothing that
  lowers the score. One text, `grading/judge.py::FINDINGS_RULE`, goes into the system prompt of
  both judges and into the `findings` field of the `submit_verdict` schema. A finding on a correct
  point is noise in the report and in the Evalboard.
- <a id="agent-judge-runs-in-container"></a>**Under docker the agent judge runs in its own
  container; under tempdir on the host.** Under `driver: docker` the judge gets a
  `DockerEnvironment` of its own, pinned to `JudgeServices.judge_image`: the image digest of the
  executed environment, so a `dockerfile_path` is never built again. The judge never runs on a
  commit of the agent's container. Under `grade_isolation: fresh` the grade runs on such a commit,
  where a root agent could have replaced the judge's CLI or the kit interpreter that runs its
  adapter, and a uid agent could have put files into the HOME that the judge's home files are merged
  into. The judge container has the task's docker config with `network: bridge`, no
  `env_passthrough`, no `extra_mounts` and no `working_dir`, and no task secret. Its environment
  mapping holds only the docker client's own variables (`env/docker.py::client_environ`), which
  never reach the container. Its workspace is the pruned scratch copy, with the reference at
  `_reference/` when the criterion asks for it. Its HOME gets only its harness contract's
  `home_files`, none with `CODER_EVAL_NO_CLAUDE_MOUNT`. Claude's are `.claude/settings.json` and
  `.claude/.credentials.json`, the host login's OAuth refresh token, which the judge's Bash and the
  agent-written scripts it runs can read under a bridge network.
  The copy and the HOME are handed over to the task's user before the turn, and the copy is given
  back before the host removes it. Its model credential reaches it through its launch
  (ADR 0009#agent-gets-one-credential), picked from the graded environment's host mapping. Under
  tempdir the agent already runs on the host as the user, so a host judge adds no exposure: it
  holds `credential_free_environ` plus its harness's `credential_variables`, and the host HOME, so
  its CLI finds the user's login. Five limits hold: the judge's Bash, and every agent-authored
  script it runs, can read its own key, the reference and its HOME files, and has a network even
  on a `network: none` task, because the judge calls its model's API; a detached grade has a
  credential-free mapping, so the judge needs a copied login file or a route credential from
  `Settings`, and with a macOS keychain login, which cannot be copied, it fails with
  `AGENT_AUTH_ERROR`; a task image without the judge's CLI fails the judge's start, as a host
  without the CLI does; a container grade with no `judge_image` is a `CheckerMisuseError`, never a
  host judge; and the recorded judge versions (`judge_packages`) are the host plugin's, while the
  CLI version is the image's, which the execute record pins by its digest.
- <a id="one-rule-picks-judge"></a>**One rule picks the judge model.** The judge and the
  recorded-commands line of `evaluate` both call `judge_model`, so the model that a user consents to
  is the model that the judge calls.
- <a id="judge-floor-wins"></a>**The judge's security floor wins over the task.** Over the task's
  `agent:` block, `judge_agent_config` forces no setting sources, a replaced system prompt, the
  ignore floor, the verdict tool and the criterion's `max_turns`.
- <a id="judge-turn-crashed-provider"></a>**A judge turn that crashed on an infrastructure fault
  escalates.** When the turn ends `CRASHED` and `boundary_of` its error kind and boundary is in
  `INFRA_BOUNDARIES` (its provider's or its sandbox's), `turn_reply` raises
  `JudgeInfrastructureError` and the row stays ungraded. The agent cannot forge the kind, which the
  decoder reads from structured fields, nor the boundary, which the runner reads from its own
  environment's fault. Another crash, a timeout and a turn with no verdict are a 0.0.
- <a id="reference-comparison-two-scorers"></a>**`reference_comparison` scores with `ast` or
  `token`.** 0.12.7's `complexity` method is not kept: its formula gives an empty file 0.8 and
  code identical to the reference 0.47, so it passes absent work and fails a perfect copy.
- <a id="system-one-judge-not-type"></a>**`system_one_judge` is not a criterion type, so a task
  that uses it fails at `plan`.** No task here or in `coder_eval_uipath` uses it, and it sends the
  agent's files to an outside service that no `llm_judge` route covers. The 0.12.x model holds the
  endpoint and the key variable as free strings, so a detached `evaluate` of a changed record would
  send a host secret to a host that the record names (compare ADR 0009#evaluate-stored-plan-refuses).

## Alternatives rejected

- **Score a task defect as the agent's 0.0.** A correct agent fails, or passes on a broken
  reference.
- **An empty gate passes.** A row passes with nothing checked.
- **A verdict as JSON in the judge's text.** It is a second parse path beside the tool schema.
- **Required findings.** A perfect verdict has nothing to cite.
- **Clamp a judge score outside [0, 1].** A score of 7 on a 0-to-1 rubric is a judge error, and
  the clamp records it as a 1.0 that passes.
- **Ask again through a multi-turn `tool_result` exchange.** It changes both transports and the
  fake transport, and a correction line in the user message does the same job.
- **Repair the `complexity` formula.** No task uses the method, and a repaired score is a new
  scorer with no baseline to compare against.
- **Retry a judge turn that hit a provider fault.** An ungraded row is visible, and the operator
  chooses when to grade again.
- **A per-instance `read_only` on every criterion type.** A judge is neither deterministic nor
  free, so only the type whose safety depends on its author gets the flag.
- **Port the 0.12.x `system_one_judge` now.** It is a large criterion that no task uses.
- **The agent judge on the host under docker.** Its Bash sees the host tools, the host HOME and
  every file the user can read, beside a container that holds the agent.
- **The agent judge in the agent's container.** The agent's processes and its changes to the
  image are there, and the judge would need the agent's network.

## Consequences

- A new live-observable type ships its verdict and cases on its entry; R08 fails a type without
  them.
- A new judge prompt block keeps its agent-authored body inside `fenced`.
- A new checker that reads task-authored material says for each failure which side it falls on.
- `Grader.success_criteria` holds the parsed criteria, so `run_command.read_only` is recorded with
  its default when a task omits it; `evaluate` compares the parsed tasks, so a stored task that omits
  the key gives no false warning.
- `run_command.read_only` keeps the 0.12.x name, so a 0.12.x task or record that sets it loads.
- A task that needs `system_one_judge` gets its model in the base package and its checker from a
  vendor package through the `coder_eval.criteria` entry point, which fixes the endpoint and the
  key variable.
