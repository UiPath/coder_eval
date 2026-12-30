# 0031. The judges

## Context

`llm_judge` and `agent_judge` grade the agent's work with a model. They put agent-authored text in
front of that model, and the agent judge runs Bash over agent-authored files, so a judge's prompt,
environment and verdict path are a trust boundary. ADR 0013 holds the rules of every criterion.

## Decision

- <a id="agent-text-reaches-judge"></a>**Agent text reaches a judge only inside a fence that it
  cannot close, framed as untrusted data.** `kernel/fence.py::fenced` is the one fence, longer than
  any backtick run in the text. Every agent-authored body is fenced, in the judges and in the
  simulator.
- <a id="judge-reads-whole-turn"></a>**A judge reads every message of a turn, and the final reply
  also in a block of its own.** `include_agent_output` gives the judge each main-thread message of
  the latest turn, in order (`schema/records/views.py::turn_text`), and each `include_dialog` reply
  holds every message of its turn. A question asked before the last message is part of the answer,
  and a rubric written for 0.12.7, whose judge read the whole turn, assumes it. When the turn wrote
  text before its last message, an `AGENT FINAL REPLY` block holds that message, so a rubric about
  "the final message" can find it. A long text keeps its start and its end. The system prompt says
  that a fence is not part of the agent's format.
- <a id="verdict-arrives-through-one"></a>**A verdict arrives through one tool, and no valid verdict
  is a 0.0, except an `llm_judge` score outside [0, 1], which is asked for again and then
  unmeasured.** A judge reports only through `submit_verdict`, whose schema is `JudgeVerdict`.
  `JudgeVerdict` refuses a score outside [0, 1] and does not clamp it, because a clamp turns a judge
  error into a pass or a fail. After `OUT_OF_RANGE_ATTEMPTS` such replies an `llm_judge` is
  `unrunnable`: it fails, and its score is unmeasured. An agent judge's invalid last call is a 0.0,
  an out-of-range one too: it reads files that the agent wrote, so a reply that the agent can steer
  must not take its criterion out of every mean.
- <a id="adaptive-only-judge-no-temperature"></a>**A judge on a Claude model that takes only
  adaptive thinking sends no temperature.** Such a model refuses a `temperature` that is not its
  default, the criterion's default of 0.0 included, so the judge grades at the model's own sampling
  (`kernel/llm/transport.py::takes_a_temperature`). On the Anthropic and Bedrock routes, `plan`
  refuses an enabled `llm_judge` whose `temperature` is not 0.0 on such a model
  (`resolve/routes.py::validate_judge_temperature`), because the judge would drop it. A LiteLLM
  judge sends the temperature, so `plan` does not check it there.
- <a id="judge-tool-forced-where-taken"></a>**The judge forces `submit_verdict` on a model that
  takes a forced tool, and a model that refuses one gets `tool_choice: auto` with the tool strict.**
  A forced tool makes the call by the API's contract, so it stays where the model takes it
  (`kernel/llm/transport.py::takes_a_forced_tool`). On the direct API, the measured models at or
  above their entry in `_FIRST_NO_FORCED_TOOL` refused a forced tool with HTTP 400, the other
  measured models took it, and `auto` with a strict tool gave a `submit_verdict` call on every model
  measured on it. The system prompt names the tool, and a reply with no tool call is the no-verdict
  0.0 (ADR 0031#verdict-arrives-through-one).
- <a id="judge-findings-lower-the-score"></a>**A judge gives one finding for each point that lowers
  the score.** Findings stay optional, and an empty list means that the judge found nothing that
  lowers the score. A finding on a correct point is noise in the report and in the Evalboard.
  `grading/judge.py::FINDINGS_RULE` is the one text of the rule.
- <a id="agent-judge-runs-in-container"></a>**Under docker the agent judge runs in its own
  container; under tempdir on the host.** The container runs the executed image, never a commit of
  the agent's container, where a root agent could have replaced the judge's CLI and any agent could
  have planted HOME files. It gets no `env_passthrough`, `extra_mounts` or task secret, only its own
  model credential (ADR 0009#agent-gets-one-credential), its harness contract's HOME files and
  `network: bridge`. With `include_reference`, the reference is staged there read-only
  (`SECURITY.md` names the root exception). A container grade with no `judge_image` is a
  `CheckerMisuseError`, never a host judge. Under tempdir the agent already runs on the host as the
  user, so a host judge adds no exposure. arch#judges holds more limits.
- <a id="judge-has-reference-variable"></a>**`$REFERENCE_DIR` names the staged reference in the agent
  judge's environment.** A hook does not read the prompt.
- <a id="one-rule-picks-judge"></a>**One rule picks the judge model.** The judge and the
  recorded-commands line of `evaluate` both call `judge_model`, so the model that a user consents to
  is the model that the judge calls.
- <a id="evaluation-backend-set-apart"></a>**`EVALUATION_BACKEND` sets the backend of the judges and
  the simulator apart from the agent's.** When it is unset, their routes are resolved from the
  agent's backend (`API_BACKEND` or `--backend`). When it is `bedrock` or `direct`,
  `resolve/routes.py::route_for_task` resolves them from that backend, and the agent's backend
  reaches only the agent route of a harness whose contract sets `honours_route`. A task's
  `checker_context.api_route.route` still wins for its judge. `litellm` is refused at load, because
  the evaluation calls run on a Claude backend, and a LiteLLM judge needs the model that only
  `checker_context.api_route` names. `plan.json` records the three routes of each task, so the
  record says where each call went.
- <a id="judge-floor-wins"></a>**The judge's security floor wins over the task.** Over the task's
  `agent:` block, `judge_agent_config` forces no setting sources, a replaced system prompt, the
  ignore floor, the verdict tool and the criterion's `max_turns`.
- <a id="judge-turn-crashed-provider"></a>**A judge turn that crashed on an infrastructure fault
  escalates.** On a fault of the judge's provider or its sandbox, `turn_reply` raises
  `JudgeInfrastructureError` and the row stays ungraded. The agent cannot forge the error kind,
  which the decoder reads from structured fields, nor the fault's boundary, which the runner reads
  from its own environment's fault. Another crash, a timeout and a turn with no verdict are a 0.0.
- <a id="judge-gets-whole-reference"></a>**A reference over its judge's limits gets no grade, nor
  does one with a part that cannot be read.** `plan` refuses it for an enabled judge with
  `include_reference`. If it becomes so after `plan`, the row stays ungraded; in a check between
  turns, the dialog ends as a crash. A judge that does not know that part of the reference is
  missing marks correct work as wrong. A file that no judge sees does not count (empty, or not UTF-8
  or a symlink, which a WARNING names). An `llm_judge` prompt still holds at most 200,000 characters
  of it, because the prompt says how many files it leaves out.
- <a id="agent-judge-raises-reference-limit"></a>**A judge takes 200 text files and 2 MiB of
  reference text, and only an `agent_judge` can raise that, to at most 1,000 files and 16 MiB
  (`max_reference_files`, `max_reference_bytes`).** It reads the reference as files; an `llm_judge`
  prompt holds only 200,000 characters of it. `JudgeCriterion.reference_limits` is the one value
  that `plan`, the copy and the redaction keys use, so the keys cover each file that a judge reads.
  The maximum bounds the host memory that the redaction keys of each running judge take.
- <a id="unreadable-judge-file-no-grade"></a>**A `$REFERENCE_DIR` entry of a judge's `files` that
  cannot be read as UTF-8 text gets no grade either.** The reason is the same: the judge would grade
  without material that the author gave it. `plan` refuses it for an enabled judge. A
  missing entry stays a block that says so, because a rubric can ask about it.

## Alternatives rejected

- **The final reply alone.** A question that the agent asked earlier in the turn does not reach the
  judge, and the judge scores it as not asked.
- **A verdict as JSON in the judge's text.** It is a second parse path beside the tool schema.
- **`tool_choice: auto` with a strict tool on every model.** It gave a verdict on every model
  measured, but only a forced tool makes the call by the API's contract.
- **Required findings.** A perfect verdict has nothing to cite.
- **Clamp a judge score outside [0, 1].** A score of 7 on a 0-to-1 rubric is a judge error, and
  the clamp records it as a 1.0 that passes.
- **Ask again through a multi-turn `tool_result` exchange.** It changes both transports and the
  fake transport, and a correction line in the user message does the same job.
- **Retry a judge turn that hit a provider fault.** An ungraded row is visible, and the operator
  chooses when to grade again.
- **The agent judge on the host under docker.** Its Bash sees the host tools, the host HOME and
  every file the user can read, beside a container that holds the agent.
- **The agent judge in the agent's container.** The agent's processes and its changes to the
  image are there, and the judge would need the agent's network.
- **A `--evaluation-backend` flag.** The evaluation backend follows the host's credentials, and
  each consumer sets the environment.
- **The setting as the default of a task's `checker_context.api_route.route`.** That path takes
  `BEDROCK_MODEL` as the judge's model, so a run would grade with another model than a run on
  `API_BACKEND=bedrock`.

## Consequences

- A new judge prompt block keeps its agent-authored body inside `fenced`.
