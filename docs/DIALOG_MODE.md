---
description: >-
  Evaluate coding agents in conversation, not one-shot — Coder Eval's dialog
  mode drives a simulated user with a persona and a goal, so you can measure
  clarifying questions, requirement discovery, and multi-turn recovery.
---

# Dialog Mode: multi-turn user simulation

Most evaluation harnesses give an agent one perfect prompt and grade the artifact. Real users
do not write perfect prompts. They ask for something vague, answer questions, change their
mind, and keep requirements back until someone asks.

Dialog mode replaces the single-shot turn with a conversation between the coding agent and a
**simulated user**: a second model with a persona and a goal. It is the only way to measure
the behaviours that exist only in conversation. To send a fixed list of authored user messages
instead, see [Scripted dialogs](#scripted-dialogs).

## When to use it

Use dialog mode when the thing that you want to score is conversational:

- **Does the agent ask?** A good agent asks a clarifying question instead of a guess when the
  request is not complete. Give the simulator a goal that keeps a requirement back, and see
  whether the agent finds it.
- **Requirement discovery.** Score whether the agent gets everything it needs across several
  turns, not whether it completes a fully specified prompt in one shot.
- **Multi-turn recovery.** The agent takes the wrong path, and the user corrects it. Does it
  recover, or does it continue on the wrong path?
- **Prompt robustness.** A terse, impatient or non-technical persona is a much harder test
  than your tuned `initial_prompt`.

Stay in single-shot mode when the task is fire-and-forget. Dialog mode multiplies the cost
and adds variance. Do not pay for it when the extra turns measure nothing.

## How it works

Add an enabled `simulation:` block to a task, and the run uses the dialog driver instead of
one single turn:

```yaml
simulation:
  enabled: true
  persona: |
    You are a user with one specific request. You give the request only when
    asked, and then you wait for the agent to do it.
  goal: |
    Get the agent to echo your string back verbatim. Reveal the string only
    when the agent asks what you want.
  max_turns: 4
```

The mechanics:

- The task's `initial_prompt` is the user's **opening message**. The simulator continues from
  turn two. It sees the agent's replies and writes the next user message.
- `initial_prompt` is **optional** in dialog mode. If you omit it, the simulator also writes
  the opening message, from its persona and goal. This is closer to a cold-start user.
- Each exchange is one user message and the agent's full response. The agent can make many
  tool calls in one exchange. Each turn after the first continues the agent's own session.
- When the agent's CLI exits at the end of a turn, the runner kills its process group. Thus a
  background server that the agent starts in one turn does not run into the next turn. This
  applies to every kind except `codex` and `antigravity`, whose SDK starts the process.
- The simulator is **one model call per utterance**, not an agent. It has no tools, and it
  **cannot see the sandbox**: no files, no terminal, no agent reasoning. It sees only what the
  agent writes in the chat. The whole dialog history goes into each request.
- Each agent reply reaches the simulator in a fenced block that is marked as untrusted data.
  Thus a reply cannot give the simulator instructions.
- The simulator's route is resolved like a judge's route, without `checker_context`: it uses
  the backend's route on the direct API or Bedrock, and on the LiteLLM backend it uses Bedrock
  when its credentials are set, else the direct API. So a dialog run needs `ANTHROPIC_API_KEY`
  or the Bedrock credentials, **even when the agent under test is not Claude**. The **model**
  is set separately by `simulation.model`, and it is not taken from the route. Thus an A/B
  that changes the subject model does not also change the simulated user. Each simulator call
  asks for extended thinking: a fixed budget where the model takes one, else adaptive thinking
  (Claude Opus 4.7 and later, Sonnet 5 and later, Haiku 5 and later, Fable and Mythos).

**Agent kinds.** The subject agent can be any kind whose [harness](GLOSSARY.md#harness) contract sets
`session_resume`: `claude-code`, `codex`, `antigravity`, `opencode`, `pi`, `grok-build`, `freehand`
and `delegate`. A kind without it is refused at `plan`. A `type: none` task cannot enable simulation.

**Early stop is not available here.** A [criterion](GLOSSARY.md#criterion) armed with `stop_early:` together with
`simulation.enabled` is an error at resolution, not a silent no-op. Use the
`run_limits.stop_early: false` kill switch to run the task anyway. Use
`stop_on_criteria_pass` (below) for the dialog equivalent.

**`coder-eval execute` refuses a dialog task**, because the dialog checks its criteria between
turns. Run it with `coder-eval run`.

The fields of the block, with their defaults, are in the
[`SimulationConfig` reference](TASK_REFERENCE.md#simulationconfig). This page does not repeat
them.

## Scripted dialogs

Sometimes the conversation itself is the benchmark: a fixed list of questions, asked in order in
one session, whose answers you grade afterwards. A simulated user would paraphrase them and add a
model call per turn. Set `turns` instead of `persona` and `goal`, and the dialog sends each turn
as you wrote it:

```yaml
task_id: onboarding-questions
description: Ask the same three questions in one session and grade each answer.
agent:
  type: codex
simulation:
  enabled: true
  turns:
    - "What does the knowledge base say about onboarding?"
    - "And about reimbursements?"
    - "Summarize both answers in two sentences."
success_criteria:
  - type: llm_judge
    description: "Each answer is grounded in the knowledge base"
    prompt: "Read the DIALOG block and grade whether every answer is grounded in the knowledge base."
    include_dialog: true
```

What is different from a simulated dialog:

- **No model plays the user.** `plan` resolves no simulator route, so a scripted dialog needs no
  `ANTHROPIC_API_KEY` or Bedrock credentials of its own. `dialog.simulator_model` is `null`, and
  the user side costs nothing.
- **`turns[0]` is the first prompt.** A scripted task sets no `initial_prompt`, and a variant
  cannot set one. A `prompt_mutations` layer is refused at `plan`. To change the script, replace
  `simulation.turns` in a variant.
- **The script is the turn cap.** The dialog ends after the last turn with `stop_reason:
  max_turns`. The fields that steer a simulated user (`persona`, `goal`, `constraints`, `model`,
  `max_turns`, `max_reply_tokens`, `effort`, `stop_token`, `stop_on_criteria_pass` and `check_criteria`)
  must keep their defaults, or `plan` refuses the task. So the criteria run once, after the last turn.
- **A turn that ends the dialog ends the script.** A turn that crashes after its retries, times
  out, breaches a `run_limits` cap or spends `simulation.max_total_tokens` (stop reason `budget`)
  stops the dialog. The later turns are not sent, and the turns that ran stay on the record.
- **A dataset fills the turns.** `${row.<field>}` is substituted in each turn, as in
  `initial_prompt`.

`n_trials: N` sends the whole script N times, each in its own session. `coder-eval execute`
refuses a scripted dialog as it refuses every dialog task; run it with `coder-eval run`.

## Designing the persona and goal

`persona` is *who talks*. `goal` is *what they want*. Keep them separate. A persona that
contains the requirements defeats the purpose.

The most useful pattern is **withholding**. Give the simulator the full goal, then tell it
not to volunteer part of it:

```yaml
persona: |
  A non-technical business analyst who knows the outcome they want but not how
  automation works. Mildly impatient, answers questions directly.
goal: |
  Build a flow that reads invoice PDFs from an Outlook folder, extracts
  vendor/amount/date, and posts the result to Google Sheets.
  Do NOT volunteer the Google Sheets requirement unless the agent asks where
  the output should go.
constraints:
  - "Do not paste code — you cannot read code."
  - "If the agent goes silent for two turns, ask 'are you still there?'."
```

Now the task measures something a single-shot prompt cannot: whether the agent asks about the
output destination at all. Add a criterion that checks the Sheets integration exists, and you
have a clean signal.

`constraints` are behavioural rules, not more requirements. Good constraints limit *how* the
simulator speaks ("no code", "one question at a time", "reveal X only if asked"). Do not write
constraints that give the agent the answer.

## How a dialog ends

After each exchange, the driver checks the stop conditions **in this order**. The first
match wins:

1. **The agent's turn did not complete.** The runner killed the turn at its timeout
   (`run_limit_exceeded`), or the turn crashed after the retries that the retry table and
   `run_limits.max_turn_retries` allow (`agent_crashed`). A crash that a retry recovered from
   does not end the dialog. After a crash, the simulator is not asked again, and the
   [replicate](GLOSSARY.md#replicate) is recorded `CRASHED`.
   A turn that ends `CRASHED` because the harness cannot enforce the cost budget
   (`ErrorCategory.AGENT_CONFIG_ERROR`) also ends the dialog as `agent_crashed`. For both reasons, the
   final grade runs only the diagnostic criteria, and no judge runs.
2. **`run_limits` breach** (`run_limit_exceeded`): a subject-agent cap tripped (a model-turn
   cap, a token budget or a USD budget).
3. **`stop_on_criteria_pass`** (`criteria_passed`): every success criterion passes. It needs a
   check after each turn (`check_criteria: every_turn` or `both`).
4. **The tool-call cap** (`tool_call_cap`): the agent reached
   [`run_limits.max_tool_calls`](TASK_REFERENCE.md#runlimits). It wins over `max_turns` and the
   budget, but not over `criteria_passed`: a turn that ran out of tool calls and also satisfied
   the criteria is a success. The cap counts the agent's tool calls over the whole dialog, not
   per exchange.
5. **`max_turns`** (`max_turns`): the cap on exchanges.
6. **`max_total_tokens`** (`budget`): the dialog budget across the simulator **and** the agent.
   It is 2,000,000 by default, and `null` removes it. It counts the uncached input and the output
   of each agent turn and of each simulator call, not the cache buckets. The simulator's prompt and
   the dialog so far are cached, so they are priced but mostly not counted. When a count was not
   measured, it counts as 0 and the driver logs one WARNING per dialog: the total is a floor. The
   driver checks the budget between turns. The dialog ends, and the task is **still scored**.
   `plan` prints the budget on the `dialog:` line of the task, and the run report has a note for
   each dialog that the budget ended.
7. **A simulator error** (`error`): the simulator call raised, its reply had no text, or the
   provider cut or refused the reply. The agent never gets a cut reply. The failure is counted, and
   the tokens of the reply are too. The row ends `CRASHED` as an infrastructure error, so it is not in
   the pass rate (the 0.12.7 files that the Evalboard reads count it as an error);
   `run --resume --retry-errors` runs it again. The error message gives the reason. For
   `max_tokens`, raise `simulation.max_reply_tokens` first, or lower `simulation.effort`. For
   `refusal` or `model_context_window_exceeded`, the agent's own output can be the cause, so
   compare the counts of these rows between agents. A cut reply that holds the stop token is not an
   error: it ends the dialog as `stop_token`.
8. **`stop_token`** (`stop_token`): only when nothing above fired is the simulator asked for
   another message. The stop token in *that new message* ends the dialog. In practice this is
   the usual end: the simulator decides, in character, that it got what it wanted.

The reason is recorded as `dialog.stop_reason` in `execution.json`, with `total_turns`,
`simulator_model`, `simulator_usage` and `simulator_failures`. Thus you can tell a
conversation that finished from one that ran out of turns. The fields are in the
[record format](RECORD_FORMAT.md#dialoginfo).

The message that carries the stop token opens no turn. So it is not in the [trajectory](GLOSSARY.md#trajectory), but
its tokens are counted in `simulator_usage`.

When there is no `initial_prompt`, the simulator writes the first message. If that message
already carries the stop token, no agent turn runs. The row ends `ENDED_BEFORE_FIRST_TURN` and is
not graded: the workspace holds nothing the agent did. The run summary prints one line that says
so, and `run` exits 1, because a row asked to be graded has no verdict. Usually the persona or the
task makes the simulator stop at once. A simulator that fails at the first message ends the row
`CRASHED` instead.

> **`check_criteria: every_turn` multiplies the criterion cost.** The criteria run again after
> every exchange, and the final grade runs them once more, so an `llm_judge` or `agent_judge`
> criterion in a 12-turn dialog runs thirteen times. That can cost more than the dialog. Use `end_of_dialog` (the default) unless you need
> `stop_on_criteria_pass` or a per-turn record. `both` is the same as `every_turn`: the final
> grade is the check at the end of the dialog.

> **A check between turns gets no grading material.** The agent runs again after the check, so
> the reference is not copied into its environment: between turns, `$REFERENCE_DIR` names a
> path that does not exist. So `plan` refuses a `run_command` whose command uses it, a
> `uipath_eval` whose eval set is a file of the reference, and a plugin's criterion that says it can
> run only at the end of the dialog, when `check_criteria` is `every_turn`
> or `both`. Set `check_criteria: end_of_dialog`. The setting is for the whole dialog, so one such
> criterion refuses the task. A `run_command` has a second way out: put every script that the
> between-turn checks run in a directory outside the grading material, and name it by the path that
> the agent's environment sees (the host path under `driver: tempdir`; under `driver: docker`, the
> destination of a read-only `extra_mounts` entry, whose source must hold no task directory). The
> agent can read such a script, so it must hold no answer. A `uipath_eval` eval set holds the
> expected outputs, so it has only the first way out. A command that reads the reference in another
> way (a script in the workspace, for example) fails between turns, and the dialog goes on.
> `reference_comparison` and the judges read the reference on the host, and work between turns.
> `$PLUGIN_DIRS` is set between turns too: the plugin is the agent's own material.
> The check runs in the live workspace, so the next turn can read the files it writes (for
> example `.pytest_cache` or a `uipath_eval` output file).
> The final grade is unchanged: it gets the grading material as usual.
>
> **A check between turns sees the run so far.** It reads the trajectory of the turns that
> ended and the CLI recorder lines that the run stored. So `command_executed`,
> `commands_efficiency`, `skill_triggered` and `cli_called` can decide `stop_on_criteria_pass`.
> A criterion that cannot run fails, with an `Unmeasured` score and the reason in `error`, so it
> never passes the gate. See [Unmeasured](GLOSSARY.md#unmeasured).

## Trials and variance

One dialog is one sample from a stochastic process: the simulator improvises as much as the
agent does. `n_trials` runs the conversation N independent times per (task, [variant](GLOSSARY.md#variant)):

```yaml
simulation:
  enabled: true
  n_trials: 5
```

Each trial is its own replicate, with its own sandbox and its own replicate directory
(`runs/<ts>/<variant_id>/<task_id>/<NN>/`, zero-padded index). The trial index is the
replicate index. When `n_trials` is more than 1, it wins over the experiment's `repeats`.

Trials are ordinary units of work. They run at the same time as far as `--max-parallel`
allows. There is no other trial-concurrency setting.

## Grading a dialog

Set `include_dialog: true` on every `llm_judge` or `agent_judge` criterion of a simulated
task. Without it, the judge sees only the agent's side. A requirement that the user stated in
turn 3 then looks like something the agent invented, and judges often score that as a
hallucination.

```yaml
success_criteria:
  - type: llm_judge
    description: "Agent satisfied the requirement the user gave mid-conversation"
    prompt: |
      Read the DIALOG block. Grade the agent on whether it satisfied the
      requirement the user actually stated — not what you assume the task is.
    include_dialog: true
    pass_threshold: 0.9
```

The dialog block is marked as `UNTRUSTED DATA`, and a rubric guard tells the judge that a
claim made only by the user is not evidence of what the agent did. The judge must not penalize
the agent for going along with it. That guard keeps a talkative simulator from spoiling the grade.

## What it costs

Budget about `simulation.max_turns × n_trials` agent turns per (task, variant). That is the
worst case, because the dialog usually stops on the stop token first.
`run_limits.max_tool_calls` limits the tool calls of one trial's whole dialog, not of each
exchange. In addition:

- **Simulator tokens**, one generation per turn: up to `simulation.max_reply_tokens` (1024 by
  default, 16384 at most) and 2048 more for the thinking, so 3072 output tokens by default. With a
  fixed budget, the thinking spends at most the 2048. Adaptive thinking can spend the whole sum,
  and then the reply is cut or has no text; a lower `simulation.effort` makes it think less. One try of a call
  has 1 s for each 50 tokens of the sum, and at least 120 s. A try that takes longer is made again, up
  to 3 times, and each try can be billed. When the last one fails, the dialog ends as a simulator
  failure and the row's cost is a floor (`cost_complete: false`). The whole history goes into each request, so the input grows with each turn. The prompt and the history are cached: a call within
  5 minutes of the last one reads them at the cache price, and a later one writes them again. A
  prompt below the model's minimum length is not cached. The tokens are recorded separately, in
  `dialog.simulator_usage`, and the row has `simulator_cost_usd`.
- **Criterion cost**, multiplied by the turn count under `check_criteria: every_turn` or `both`.

Cap it with [`run_limits`](TASK_REFERENCE.md#runlimits), but know the boundary: the
`run_limits` budgets count the **subject agent only**, so they do not see the simulator's
spend. To limit the conversation as a whole, use `simulation.max_total_tokens`, which counts
the uncached input and the output of both sides. The simulator's cached prompt is priced, but not
counted.

## Dialog mode as an experiment axis

A variant can override any field of the `simulation:` block, so the conversation itself
becomes the thing under test. A variant sets a partial `simulation:` block that is merged
onto the task's:

```yaml
variants:
  - variant_id: patient-user
    simulation:
      persona: "A patient engineer who answers questions precisely."
  - variant_id: terse-user
    simulation:
      persona: "A terse, impatient user who gives one-line answers."
```

Useful axes are the persona (terse or talkative, technical or not), how much the goal keeps
back, and `n_trials` as a trade between cost and confidence. `-D` cannot set a `simulation`
field: its roots are `agent`, `run_limits` and `sandbox`. See
[A/B Experiments](AB_EXPERIMENTS.md) for the experiment layer.

## Security posture

The task's `reference` solution **never** reaches the simulator, as it never reaches the coding
agent. A simulator that could read the reference would put it in the dialog, and the agent
would be graded against an answer it was given.

The simulator's system prompt holds `persona`, `goal`, `constraints`, the task's
**`description`**, and the `initial_prompt` when there is one. It is easy to forget
`description`: it looks like private evaluator metadata, but the simulator gets it verbatim. If
your persona keeps a requirement back, do not write that requirement in `description`, or the
simulator can volunteer it.

## See also

- [`SimulationConfig` reference](TASK_REFERENCE.md#simulationconfig): every field and its
  default.
- [Task Definition Guide → Simulation](TASK_DEFINITION_GUIDE.md#simulation-multi-turn-user-dialog).
- [A/B Experiments](AB_EXPERIMENTS.md): personas as variants.
- [`RunLimits` reference](TASK_REFERENCE.md#runlimits): the caps that limit a dialog's cost.
