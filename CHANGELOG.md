# Changelog

All notable changes to coder-eval. The release workflow (`.github/workflows/release.yml`) cuts a
GitHub release from the section of the tag's version.

## 0.20.0 — Unreleased

0.20.0 is a full rewrite of coder-eval. The framework has new layers, new records and a plugin
SPI, and each harness is a package of its own. `docs/design/architecture.md` describes the design,
and `docs/adr/` records each decision.

The task YAML, the experiment YAML and the command line of 0.12.7 stay, with a small number of
breaking changes. `coder-eval plan` refuses a task that 0.20 cannot run, and its message tells you
what to change. The changes that most often break a task: the agent cannot read the task directory
while it runs, and no environment sets `$TASK_DIR` (put the file under `reference:` and read it
through `$REFERENCE_DIR`); under docker the agent runs as uid 1000 (see "Migrating a task image that
needs root" in `docs/DOCKER_ISOLATION.md`); a Claude Code task that sets no `permission_mode` runs
`bypassPermissions`, and its `allowed_tools` now limits the tools that the CLI offers; and a
`run_command` criterion with a `timeout` below 1 is refused at load (0.12.7 timed the command out
at once, so the criterion could never pass). A Claude Code `allowed_tools` list of only `mcp__`
tools offers no built-in tool. A task or an experiment that uses a key or a criterion
type that 0.20 removed is refused at load, and where a replacement exists, the message names it:
the `system_one_judge` criterion type (use `llm_judge` or `agent_judge`), the `log` key of
`cli_called`, `similarity_threshold` on `reference_comparison` (use `pass_threshold`; 0.12 always
replaced `pass_threshold` with `similarity_threshold`, default 0.8, and 0.20 passes the criterion at
its own `pass_threshold`, default 0.8), `initial_prompt_file` on a task or a variant,
`environment_notes` and `working_directory_prefix` on a task, `system_prompt_file` and
`context_window` on the agent, `sdk_options` on a Codex, OpenCode, Antigravity or Delegate agent,
`tool_output_token_limit` on a Codex agent, `require_token_telemetry` on an OpenCode agent,
`session_id` on a Delegate agent, `egress_allowlist`, `grading_network` and
`grading_egress_allowlist` under `sandbox.docker`, and `driver` on a variant or on the experiment
defaults (use `sandbox.driver`). An experiment layer and `-D` give the same message, with one
exception for a key that an agent kind removed. An `agent.by_type.<kind>` entry gets the message of
that kind. In `-D` and in each other `agent` dict of an experiment, the key gets the message of the
kind only when another kind has it as a field, such as `sdk_options` (in the `agent` dict of an
experiment, a `null` value of such a key is dropped); a key that no kind has (for
example `tool_output_token_limit`) gets an "unknown field" message, because the check there does
not know the kind.

More changes from 0.12 (0.12.7 to 0.12.20). A clause that names a later release says when 0.12
added the key or the behaviour; every other clause is also a change from 0.12.7. `sandbox.docker.network: llm_only` and the keys `egress_allowlist`,
`grading_network` and `grading_egress_allowlist` (0.12.17) are refused, because 0.20 has no egress
proxy: use `none` (no network) or `bridge` (full network). `agent.context_window` (0.12.13, Claude
Code and Codex) is refused: no task field sets the compact window. Codex pins
`tool_output_token_limit` at 10000, the 0.12.19 default, and a task cannot set it. Only Claude Code
has `sdk_options`: for a reasoning effort, set `agent.effort` on Codex and Delegate, `agent.variant`
on OpenCode and `agent.thinking_level` on Antigravity. In 0.12, `sdk_options.effort` was the only
effort setting of Codex (0.12.19 and 0.12.20) and of Delegate (from 0.12.12; 0.12.7 to 0.12.11 had
`agent.effort`), and 0.12.19 added it on OpenCode and Antigravity beside `variant` and
`thinking_level`. Claude Code refuses `user` and `max_buffer_size` in `sdk_options` at load (0.12
sent them to the SDK): only the SDK's own transport reads them, and coder-eval replaces that
transport. `coder-eval migrate` quarantines a 0.12 replicate whose task set one of them. A Codex
skill is a copy in `.agents/skills`, made again before each turn, as from 0.12.14 (0.12.7 made a
link); 0.20 also replaces a folder of that name that is already there. 0.12
ignored an unknown top-level task key with a warning, and 0.20 refuses it; `environment_notes` gets
a hint (put the text in `initial_prompt`). 0.20 sends each prompt as written: 0.12 put
`Your working directory is: <path>` before it (from 0.12.17, `working_directory_prefix: false` stops
it). `experiments/default.yaml` sets no `allowed_tools` and no `permission_mode` (0.12 set the list
`Bash`, `Read`, `Write`, `Edit`, `Glob`, `Grep`, `Skill` and `acceptEdits` for every kind), so
Claude Code offers all its tools, WebFetch included. The default model is `claude-sonnet-5-5`, for
Claude Code only (0.12 set `claude-sonnet-4-6` for every kind). The default run limit is
`max_tool_calls: 1000`. It, and a `max_turns` that a task sets, count for the task across its
retries and dialog turns (0.12 set `max_turns: 100`, main-thread model calls for each iteration, and
each retry and each dialog exchange started a new count), so a dialog task that set `max_turns` for
one exchange needs a larger value. `expected_turns` counts main-thread model turns, like `max_turns`
(0.12 counted the visible tool calls and the final reply over the whole task): that target is
`expected_tool_calls`, so rename the key in a task written for 0.12; `plan` drops `expected_turns` on
a harness with no per-response turn boundary. A gating criterion with `pass_threshold: 0` fails
when its checker cannot measure a result (0.12 passed it at a score of 0); `plan` warns for each
such criterion: set `weight: 0` for an informational criterion. A row whose criterion could not run
lowers that criterion's `completion_rate` (0.12 counted it as completed; see `docs/USER_GUIDE.md`).
In the experiment table, the duration of a task is the mean over the replicates that are not
errors, and a task whose timed replicates are all errors has no duration, so `Avg Duration (s)`
leaves it out and is `N/A` when no task of the variant has one (0.12 divided the sum of the other
replicates by every replicate). Under docker, `plan` refuses an `extra_mounts` source that overlaps
the grading material, so a mount of a whole tasks repository is refused for each of its tasks:
mount only the directory that the agent needs (see `extra_mounts` in `docs/TASK_REFERENCE.md`). A
dialog that checks its criteria between turns (`check_criteria: every_turn` or `both`) gets no
grading material between turns, so `plan` refuses a `run_command` whose command uses
`$REFERENCE_DIR` and a `uipath_eval` whose eval set is a file of the reference (0.12 set
`REFERENCE_DIR` for each check); see "A check between turns gets no grading material" in
`docs/DIALOG_MODE.md`. `sandbox.limits.timeout` has no default (0.12 used 300 seconds for a
sandbox command): it bounds nothing, and `plan` warns when a task sets it. The default `post_run`,
which removed `node_modules` and `.npm-prefix`, is gone. An armed `command_executed` that can pass
live counts only a successful command: `require_success` is true when the task does not set it, and
`false` is refused (0.12 counted a failed command). A provider 5xx is an agent crash, tried 3 times
in all and retried only before the first tool call (0.12 tried it 4 times as `AGENT_API_ERROR`).
A decoder names `agent_api_error` only for a field that says a delivery to the vendor's backend
failed; it has the `provider` boundary, so the row leaves the rates, and it is retried as a crash is.
A context-window stop that Codex or OpenCode reports is `agent_context_limit`, and the runner does
not retry it. An OpenCode `APIError` takes its kind from the HTTP status in `error.data.statusCode`
through the shared table: 429 is `agent_rate_limit`, which the runner retries, 401 and 403 are
`agent_auth_error`, and 402 is `agent_billing_error`. A Claude Code tool result or a Codex command
output that nests deeper than the JSON parser can read is kept as text, and the decode does not
stop. With `match_on: simple_commands`, the body after a `function NAME` header or after
`coproc NAME` before a compound command (`{`, `while`, `until`, `if`, `for`, `select`, `case`,
`[[`) and the command after `coproc` are simple commands, and a `>|` or `<&` redirection is removed
with its target, so the target is not a command.
`plan`, `run` and `export` refuse a task that holds a GitHub token (`ghp_`, `gho_`, `ghu_`, `ghs_`,
`ghr_` or `github_pat_`) or a Slack token (`xoxb-`, `xoxp-` and the other `xox` prefixes) inline, and
records and output show each one as `(REDACTED)`.
A judge call through LiteLLM records the cache write of its prompt as `cache_creation` (0.12 booked
it as fresh input), and a fresh input that the cache counts exceed is unmeasured, not `0`. Under
docker the default `env_passthrough` has no `CODEX_API_KEY`, `GEMINI_API_KEY` or `TYPESAFE_API_KEY`:
each of the first two reaches only the agent of its own harness, and the third went with
`system_one_judge`. Under docker, a link that the grader layer's `readlink -f` cannot resolve (a
chain past its depth) is outside the workspace, so a criterion does not read through it, and a
workspace root that does not resolve is an environment error. A wrapped command (the agent, a grade
command, a framework command) that the daemon starts after its handshake gave up exits 124 and runs
nothing. A Delegate task on tempdir with two or more plugin sources, or with one source that is a
skill, offers the skills of each source: the host copies them into one folder for each replicate
(0.12.7 offered only the `skills` folder of the first plugin and warned about the others). A run
starts its tasks in an order that its run id seeds, and `--resume` keeps it; the tasks of one skill
or one dataset file no longer start together. A Codex main-thread agent step records
`first_output_latency_ms` in `trajectory.json`, and it is null on the other harnesses.

The simulated user is one model call with the dialog in the request, not a Claude Code agent. Each
call asks it to think before it answers, as the 0.12 agent did: with a fixed thinking budget where the
`simulation.model` takes one, else with adaptive thinking (Claude Opus 4.7 and later, Sonnet 5 and
later, Haiku 5 and later, Fable, Mythos), where the model decides whether it thinks.
`simulation.max_reply_tokens` (default 1024, at most 16384) is what one call has for its message,
beside the thinking. `simulation.effort` (`low` to `max`, not set by default) steers the thinking of a
model that takes only adaptive thinking, and `plan` refuses it for another model. When a simulator
call fails, the row's cost is a floor (`cost_complete: false`), because the call can have been billed.
A simulated message with no text, or one that the provider cut or refused, ends
the dialog as a simulator failure, and the row is `CRASHED`, an infrastructure error that the pass
rate leaves out (the 0.12.7 files that the Evalboard reads count it as an error).
`simulation.max_turns` and `simulation.turns` go up to 500 (0.12.7: 100).
Each simulator call caches its prompt and the dialog so far. The cached tokens are priced, but
`simulation.max_total_tokens` does not count them, as in 0.12.7. In `task.json`,
`simulator_input_tokens` holds only the uncached input. That budget is 2,000,000 by default
(0.12.7: no budget), and `null` removes it. `plan` prints the turn cap and the token budget of each
simulated task, and the run report notes each dialog that the budget ended.

Three 0.12.7 options are refused, and the message names the replacement: `report --rebuild` (use
`coder-eval aggregate <run dir>`), and `--logging-dir` (use `--run-dir` for the records or
`--log-file` for the log) and `--artifacts-dir` (use `--workspace-dir`) of `run` and `execute`. The
internal `_run-task-internal` command is gone. `coder-eval init [task|experiment] [-o PATH]`
creates a task or experiment YAML file from prompts and refuses to overwrite a file. `plan` takes `-T`, `-m`, `-D`, `--driver`, `-b` and
`--repeats`, as `run` does. A bad setting in the environment stops a command with exit 2 and one line
that names the variable. `LOG_LEVEL` must be the name of a logging level: an unknown name stops every
command with exit 2 (0.12.7 used `INFO`). `[uipath]` reads `CODER_EVAL_REMEDIATE_HOME_PLUGINS` as a
boolean in any case (`1`, `true`, `yes`, `on`, `t` or `y` is on; `0`, `false`, `no`, `off`, `f`, `n`,
empty or unset is off), and under docker any other value fails the workspace build of each replicate
(0.12.7 read `1`, `true` or `yes` as on and any other value as off). Under docker the flag cleans only
the run's copied HOME. On tempdir the flag is ignored with a warning (0.12.7 deleted
`$HOME/node_modules/@uipath` of the HOME it ran under, on a local run the host's).
`tools/litellm_proxy/start-litellm.sh` has no fixed fallback key: with no `LITELLM_AUTH_TOKEN` in
`.env` and no exported `LITELLM_MASTER_KEY`, it generates a random key and prints it (0.12.7 used
`sk-spike-local`). The LiteLLM cost logger (`tools/litellm_proxy/cost_logger.py`) logs a failed
write of a cost record as an error with its traceback, and the proxy still answers the call
(0.12.7 dropped the failure with no log). `make test-smoke` requires the smoke-fail bucket to exit 1
with every row in the `failed` category (`tools/check_smoke_fail.py` reads `run.json`), so a crash
or a dead credential fails the target.

The run directory and its records are new (`docs/RECORD_FORMAT.md`). A run also writes the 0.12.7
roll-ups that Evalboard reads. In `task_results`, `task.json` and `suite.json`, a row that is not
ungraded and has no measured weighted score (a crash, a timeout, a budget stop, a build failure, a
refusal) has `weighted_score` 0.0, as 0.12.7 wrote; an ungraded row and a migrated `null` stay
null; the typed row in `rows` keeps the score unmeasured. That 0.0 is not a verdict: in
`experiment.json`, `variant.json` and `suite.json`, a variant or a suite whose rows include ungraded
rows and no other row with a grade has no pass rate and no mean, as in the bridge keys of
`run.json`. The `variant_results` of such a variant have a `null` `weighted_score` and its
`per_replicate_scores` are empty lists, so `best_variant`, `is_tie` and `score_spread` can change on
a task that it shares. `tasks_measured` counts the tasks with a grade on a row that is not
ungraded; 0.12.7 also counted a task whose only such rows had no grade, for example a crash or a
build failure, so the count can be lower in a graded run too. A task that two or more variants ran,
with no such grade in any, is a tie. In `error_details`, `is_retryable`
(`ExecutionError.retryable`) is true when the error's kind has a retry in the retry table, also when
the retry option or the tool-call guard stopped the retry. For an error of the same kind on the
first dialog iteration, this is the value that 0.12 wrote; 0.12 read the kind's retries at the
dialog iteration of the error, so on a later iteration it could write false.
`retry_delay_seconds` has a new meaning: the wait that occurred before the attempt that ended the
phase, null on a first attempt. 0.12 wrote a jittered backoff that it computed for a next retry,
also after the retries of the turn ran, and 0.0 when `is_retryable` was false. `coder-eval
migrate <old run dir>` converts a run that 0.11.5 to
0.12.20 wrote (`docs/USER_GUIDE.md`): it drops a 0.12 key that holds its default, so a Delegate
run migrates when its `session_id` is unset and its `sdk_options` (0.12.12 and later) is empty, and it
keeps a dataset row's suite. A replicate with a `null` score that no criterion checked (a crash, a
timeout or a budget stop of a 0.12 `execute` run, or a replicate that 0.12 could not start or whose
container left no record) migrates with no grade, so it is not measured, as in the `run.json` of
0.12. An interrupted `execute` replicate, which 0.12 wrote as `FAILURE`, migrates as `NOT_GRADED`:
it leaves the pass rate, so the rate of a run that also has graded rows can go up, and the JUnit
report shows it as skipped, not as a failure. A suite with a threshold that has an ungraded row and
no other row with a grade has no mean, and its gate is `not evaluated`, not `failed`; a suite in
which every replicate failed keeps its 0.0 mean and its `failed` gate. A replicate with a `null`
score and a criterion that ran keeps its grade and is measured, though 0.12 did not count it in
`tasks_measured`. A run that an earlier 0.20 build migrated can hold a grade for a replicate that
0.12 did not grade: migrate the old run again, with `--out` and a new directory. A `task.json` that
holds a value of the wrong type gives a quarantined row, and the migration goes on. A header value
of the old `run.json` or `experiment.json` that the plan refuses (a `max_parallel` that is not a
JSON integer of 1 or more, `true` included, a `start_time` that is not a time, a `run_id` that is
not a string) takes its fallback with a warning, and the migration goes on. `reference_comparison`
scores without difflib's autojunk up to
5000 AST nodes or tokens (0.12.7 applied it from 200), so a file of more than a few dozen lines
scores differently from 0.12.7; and a replicate that ends in an execution fact (crash, timeout,
token or cost budget) has no reference similarity (0.12.7 also had none for a crash or a timeout,
but scored a budget stop). A tool call whose result is `permission_denied` does not
engage a `skill_triggered` skill (0.12 counted every call that was made); a call that failed
(`error`) engages. Both judges give a
finding only for a point that lowers the score, so a perfect verdict can have no findings (0.12
gave a finding for every point). A judge with `include_agent_output` reads every message of the
latest turn, as in 0.12.7, and also gets the turn's last message in an `AGENT FINAL REPLY` block.
A judge with `include_reference` does not grade with a reference over 200 text files or 2 MiB of
text, or one with a part that cannot be read: `plan` refuses it (set `include_reference: false` on a
judge that does not need the reference, or raise `max_reference_files` and `max_reference_bytes` on an
`agent_judge`), and a reference that grew after `plan` leaves the row
ungraded, or ends the dialog as a crash in a check between turns (0.12.7 graded with the part that
fitted). A WARNING names each file of the reference that no judge gets (a symlink, or not UTF-8). A
`$REFERENCE_DIR` entry of a judge's `files` that exists but is not readable UTF-8 text is refused by
`plan`, and leaves the row ungraded when it becomes so later (0.12.7 gave the judge an error text). The limit
of 200,000 characters on an `llm_judge` prompt stays.
A `run_command` criterion can set `ungraded_exit_code`, the code by which a trusted grader says that
it could not grade (an expired login, a service that is down). The row then stays ungraded, and
`run --resume` grades it again. The code is from 3 to 125, and the criterion has a weight above 0.
An `llm_judge` on a Claude model that refuses a forced tool call
(Opus and Sonnet 5.5 and later, Fable and Mythos 5.1 and later) gets its verdict tool on
`tool_choice: auto` with a strict schema (0.12.7 forced the tool on every model, and such a model
refused the call with HTTP 400). A judge on a Claude model that takes only adaptive thinking sends
no temperature, and on the Anthropic and Bedrock routes `plan` refuses an enabled `llm_judge` whose
`temperature` is not 0.0 on such a model (0.12.7 sent the temperature on every model, and such a
model refused the call). A budget stop names its budget, also when the CLI reports its own
error for the interrupt. A token or cost budget that the last usage of a turn crosses ends the
attempt with its budget outcome, and the row has the budget status, as in 0.12.7. A deadline that
expires while any kill of the runner runs keeps the outcome of that kill. `run.json`'s
`environment_info` carries `skills_git_commit` (the commit of the git checkout that holds the first
staged plugin source; `CODER_EVAL_SKILLS_DIR` is not read, and a run that stages no plugin records
no commit), and `cli_version` also for a `uip` outside a `node_modules/@uipath` tree (its
`uip --version` in the environment), unless a `record_cli` shim or a mock `uip` on the PATH prepend
hides it. A Codex, Pi or Grok Build turn names the model that the harness applied in its `model` (on
Pi, the `provider/model` id), also when the task sets `agent.model`, and a Codex or Pi step names it
in `model_name`; when the launch pins no model, that model also prices the turn. A Claude Code or
Delegate turn that ends before its first model message names the model that the harness applied (on
Bedrock, the `us.` id). `requested.model` is the model that the launch pins: on Antigravity
`ANTIGRAVITY_MODEL` or the built-in default, on Codex `CODEX_MODEL`, on Claude Code the route's
model, and on Bedrock (Claude Code and Grok Build) the inference-profile id. The rate card and
the Evalboard price Claude Opus 5.6 and Sonnet 5.6. The Evalboard also prices
`grok-4-1-fast-reasoning`, and prices the cache writes of five hyphenated ids (`gpt-5-4`, `gpt-5-5`,
`gemini-3-1-pro-preview`, `gemini-3-5-flash`, `gemini-3-6-flash`) as the rate card does.
An Antigravity run with no `agent.model` is now
priced. `max_usd` is priced with the model the run launches with, so a task
with no `agent.model` is accepted on Antigravity (its default is priced), on Codex with a priced
`CODEX_MODEL`, and on Claude Code and Grok Build with a priced gateway model. A turn whose
sub-agent ran a model that the rate card does not price is unpriced, and its row's `cost_complete`
is false, unless the harness reports the turn's cost: only the main thread's share takes the
requested model's rate. Under `max_usd`, such a turn is unenforceable, and the attempt ends
CRASHED. A dialog that
checks its criteria between turns (`every_turn` or `both`) and whose task has a criterion that makes
paid calls (an enabled judge, or a plugin's type that says so) has `cost_complete: false` also when
its last grade ran no such check (a crash or a budget stop), because the paid calls of the
between-turn checks are not booked. These also make `cost_complete` false: a check that used tokens
with no price (also in a migrated 0.12 run), a paid check that reported no usage and no cost, a judge
with a call that reported no usage, a paid check that raised an exception that its grade records (a judge's infrastructure
fault, a misuse of the checker and an environment failure leave no grade, so they do not), and a judge
agent that timed out or crashed, whose result keeps the usage and the known cost of its turn as a floor. The `usage` and the `cost` of
a check are on its criterion result, not in the `detail` of a judge, and `judge_cost_usd` sums the
costs of all checks, so the `run.md` label `Eval Overhead (judge + simulator)` is
`Eval Overhead (checks + simulator)`. A declined Codex call
is recorded as `permission_denied`, not `error` (a file change) or `unknown` (a command). `plan`
refuses a `CODEX_BASE_URL` that is not an http(s) URL with a host, that has a malformed host or port
(port 0 included), or that carries a user name, a password, a query or a fragment.

`coder-eval` installs the `none` and Claude Code harnesses. The extras `[codex]`, `[antigravity]`,
`[opencode]`, `[pi]`, `[grok-build]` and `[freehand]` install the other harnesses (Grok Build is
new, and it runs on the direct, Bedrock and LiteLLM backends), `[uipath]` installs the Delegate
harness and the `uipath_eval` criterion, and `[harbor]` installs the Harbor export. `[all]` installs
every harness and `[uipath]`. `docs/agents/` has one page for each harness.

The `freehand` kind is new (`coder-eval-freehand`, the `[freehand]` extra). It runs the `freehand`
CLI of the `freehand-ai` package, 0.1.5 or later, which you install apart: on the direct backend
with the Anthropic provider or the OpenAI provider (`agent.provider: openai`), on Bedrock with the
Anthropic provider, and on LiteLLM with both. It books its usage for each model call from its
session journal, so a token budget, `run_limits.max_turns` and `max_tool_calls` stop a turn after a
model call, and its cost is the rate-card estimate. The status of each `bash` call that ran comes
from the suffix that Freehand appends to the result on stdout; the journal gives only the error of a
call that did not run or whose result has none, so a record that the agent appends to its journal cannot make a call succeed. When `[freehand]` is installed, `OPENAI_API_KEY` is a model credential. Under
docker, only a Freehand launch on the direct backend gets it: the launch carries the first provider
key that the host holds, the key of `agent.provider` first. Pi, OpenCode and the commands of a task
no longer get it as a task secret. `FREEHAND_OPENAI_BASE_URL` sends the OpenAI provider to another
OpenAI-compatible endpoint, such as Azure OpenAI. `EVALUATION_BACKEND` sends the judges and the
simulator to `bedrock` or `direct`, apart from the agent's backend, so Freehand's OpenAI provider can
run on `--backend direct` while the grading stays on Bedrock. The framework image
(`make docker-image`) carries `freehand` 0.1.5 in its own venv; the runtime kit does not. Each
plugin skill is a copy in `$FREEHAND_HOME/skills`, not a link, so the main guard of a Node script
in a skill runs its main.

`uipath_eval` is a criterion of the `[uipath]` package, not of the core. Without the extra, a task or
a stored run that uses it, in its plan or in a re-grade, is refused when it loads, and `migrate`
quarantines a 0.12 replicate that uses it. A task whose criterion type or agent kind has no installed package is refused also when it
has `skip: true`. `plan` refuses a template or a docker build context that holds the eval set file of
a `uipath_eval` criterion. A template that is the reference directory, or is in it, passes when the
reference is apart from the task directory, because a task can start from its reference
(`docs/adr/0014-what-plan-refuses.md#build-context-template-material`).

A plugin can register its own criterion type, with its own model, result data and cost
(`docs/EXTENDING.md#2-criterion-types`). `coder-eval export` refuses a task that uses the type of a
package that no `coder-eval` extra installs. A criterion package that does not load
logs a WARNING, and only a task or a stored run that uses its type is refused, with the reason.
Its check can run the built-in agent judge with `coder_eval.spi.run_agent_judge` when its model derives
from `AgentJudgeCriterion` (`docs/EXTENDING.md`, "Run an agent judge"). When a check runs several sessions,
each later transcript is `judge/<grade>-<n>-<k>.yaml`, from `-2`. The result has the reference text
removed; `on_verdict` gives the check the verdict before that removal.

An `agent_judge` runs with `strict_mcp_config`, so it no longer loads the connectors of a claude.ai login
or the MCP servers of a plugin.

An `agent_judge` with a staged reference has `$REFERENCE_DIR` in its environment, so a hook in its
`claude_settings` can run a script of the reference (`docs/TASK_DEFINITION_GUIDE.md`). The 0.12 judge had
the reference at `_reference/` in its working directory; that path does not exist, so use the variable.
`plan` refuses an enabled judge whose `agent:` block names `$REFERENCE_DIR` with no staged reference, names a
file that the reference does not hold, or names `$TASK_DIR`. The prompt of a judge with a `$REFERENCE_DIR/`
entry in `files` now says that its shell has the variable, so the score of such a judge can move.
The consent line of `coder-eval evaluate` shows the prompt and the `agent:` block of an agent judge, with its
tools and hooks.

A plugin registers in `coder_eval.harnesses`, `coder_eval.criteria` or `coder_eval.workspace`. The
0.12 `coder_eval.plugins` group is not read: when a package installs an entry point in it, each
command logs a WARNING that names the entry point (`docs/EXTENDING.md`, "Moving a 0.12 plugin").
A harness can resolve its contract for each config with `Harness.contract_for`; `plan` records the
resolved contract in `plan.json`, and the run, `aggregate --rederive` and every check read it, not
the contract of the class installed later. A `CliHarness` can name files for the runner to follow (`CliLaunch.follow`,
`coder_eval.spi.FollowedFile`): the runner stores each new line of each file in `stream.jsonl`, and
the decoder reads it; `coder_eval.testing` gains `FOLLOW_WRITER` and `assert_followed` to test a
followed file.

## v0.12.20 (2026-12-11)

### Bug Fixes

- **antigravity**: Gate run_workflow with Task and keep start_subagent as an alias
  ([#276](https://github.com/UiPath/coder_eval/pull/276),
  [`022f28c`](https://github.com/UiPath/coder_eval/commit/022f28c3dbe1601995b4fe8a8b34c98e499b1991))

- **deps**: Bump filelock to 4.3.3 to clear new pip-audit advisories
  ([#276](https://github.com/UiPath/coder_eval/pull/276),
  [`022f28c`](https://github.com/UiPath/coder_eval/commit/022f28c3dbe1601995b4fe8a8b34c98e499b1991))

### Code Style

- **antigravity**: Ruff format the renamed subagent test
  ([#276](https://github.com/UiPath/coder_eval/pull/276),
  [`022f28c`](https://github.com/UiPath/coder_eval/commit/022f28c3dbe1601995b4fe8a8b34c98e499b1991))

### Continuous Integration

- Ignore the three unfixed orjson advisories in pip-audit and osv-scanner
  ([#276](https://github.com/UiPath/coder_eval/pull/276),
  [`022f28c`](https://github.com/UiPath/coder_eval/commit/022f28c3dbe1601995b4fe8a8b34c98e499b1991))

### Features

- **antigravity**: Bump google-antigravity to 0.1.24 and refresh the rate card
  ([#276](https://github.com/UiPath/coder_eval/pull/276),
  [`022f28c`](https://github.com/UiPath/coder_eval/commit/022f28c3dbe1601995b4fe8a8b34c98e499b1991))

- **antigravity**: Bump google-antigravity to 0.1.24, default to gemini-4-hydrogen, refresh the rate
  card ([#276](https://github.com/UiPath/coder_eval/pull/276),
  [`022f28c`](https://github.com/UiPath/coder_eval/commit/022f28c3dbe1601995b4fe8a8b34c98e499b1991))


## v0.12.19 (2026-12-04)

### Bug Fixes

- **agents**: Classify failures from SDK metadata
  ([#254](https://github.com/UiPath/coder_eval/pull/254),
  [`1292bd0`](https://github.com/UiPath/coder_eval/commit/1292bd0126dba6c997e9bcdeac7128f0b1b8e124))

- **agents**: Preserve structured SDK failure categories
  ([#254](https://github.com/UiPath/coder_eval/pull/254),
  [`1292bd0`](https://github.com/UiPath/coder_eval/commit/1292bd0126dba6c997e9bcdeac7128f0b1b8e124))

- **agents**: Switch off the web tools that allowed_tools leaves out
  ([#273](https://github.com/UiPath/coder_eval/pull/273),
  [`ebf8bb4`](https://github.com/UiPath/coder_eval/commit/ebf8bb4def18147273002434133b882b08f7fc6c))

- **antigravity**: Accept sdk_options.effort under the docker driver
  ([#274](https://github.com/UiPath/coder_eval/pull/274),
  [`1ed1642`](https://github.com/UiPath/coder_eval/commit/1ed16422e70991f39ebfdae61858dedda2d8323a))

- **claude-code**: Record the Bedrock route model as model_used
  ([#249](https://github.com/UiPath/coder_eval/pull/249),
  [`d2b55b4`](https://github.com/UiPath/coder_eval/commit/d2b55b401f678ae5e35308142390299434338ca2))

- **claude-code**: Tighten model_used review follow-ups
  ([#249](https://github.com/UiPath/coder_eval/pull/249),
  [`d2b55b4`](https://github.com/UiPath/coder_eval/commit/d2b55b401f678ae5e35308142390299434338ca2))

- **codex**: 1/4 — give the app-server the custom provider so openai-codex 0.167+ accepts turns
  ([#259](https://github.com/UiPath/coder_eval/pull/259),
  [`715fad7`](https://github.com/UiPath/coder_eval/commit/715fad733d81f44b6560c7eb701a26e8404ac0ec))

- **codex**: Address review findings on the app-server provider seam
  ([#259](https://github.com/UiPath/coder_eval/pull/259),
  [`715fad7`](https://github.com/UiPath/coder_eval/commit/715fad733d81f44b6560c7eb701a26e8404ac0ec))

- **codex**: Bound tool_output_token_limit and document the exec ceiling
  ([#267](https://github.com/UiPath/coder_eval/pull/267),
  [`15410bb`](https://github.com/UiPath/coder_eval/commit/15410bb502cd40aad9548fd23acfcedef78279b6))

- **codex**: Exclude compaction estimates from model call count
  ([#252](https://github.com/UiPath/coder_eval/pull/252),
  [`957edf5`](https://github.com/UiPath/coder_eval/commit/957edf5a38ffd28fdc22b706ab8efebed3cd3a9a))

- **codex**: Give the app-server the custom provider so openai-codex 0.167+ accepts turns
  ([#259](https://github.com/UiPath/coder_eval/pull/259),
  [`715fad7`](https://github.com/UiPath/coder_eval/commit/715fad733d81f44b6560c7eb701a26e8404ac0ec))

- **codex**: Harden compaction usage accounting regressions
  ([#252](https://github.com/UiPath/coder_eval/pull/252),
  [`957edf5`](https://github.com/UiPath/coder_eval/commit/957edf5a38ffd28fdc22b706ab8efebed3cd3a9a))

- **codex**: Reject a credential in CODEX_BASE_URL and address PR review nits
  ([#259](https://github.com/UiPath/coder_eval/pull/259),
  [`715fad7`](https://github.com/UiPath/coder_eval/commit/715fad733d81f44b6560c7eb701a26e8404ac0ec))

- **codex**: Send effort through thread.turn, reject non-string tiers, show it in reports
  ([#269](https://github.com/UiPath/coder_eval/pull/269),
  [`cec769e`](https://github.com/UiPath/coder_eval/commit/cec769efdfeb3c82d6e20e0d488a57ee3205070e))

- **codex**: Warn about the exec ceiling at agent start
  ([#267](https://github.com/UiPath/coder_eval/pull/267),
  [`15410bb`](https://github.com/UiPath/coder_eval/commit/15410bb502cd40aad9548fd23acfcedef78279b6))

- **criteria**: Address review on command_executed haystack
  ([#242](https://github.com/UiPath/coder_eval/pull/242),
  [`d8011f0`](https://github.com/UiPath/coder_eval/commit/d8011f0df9c01cb2099c8d33cf009aa4f9ca870e))

- **criteria**: Command_executed with no tool_name searches only the command param
  ([#242](https://github.com/UiPath/coder_eval/pull/242),
  [`d8011f0`](https://github.com/UiPath/coder_eval/commit/d8011f0df9c01cb2099c8d33cf009aa4f9ca870e))

- **criteria**: Count unreadable classification_match rows as misses
  ([#256](https://github.com/UiPath/coder_eval/pull/256),
  [`42f7231`](https://github.com/UiPath/coder_eval/commit/42f723108d974bf9eb9b91f8e4e520d8f6207b05))

- **criteria**: Keep the read error on unreadable classification_match rows
  ([#256](https://github.com/UiPath/coder_eval/pull/256),
  [`42f7231`](https://github.com/UiPath/coder_eval/commit/42f723108d974bf9eb9b91f8e4e520d8f6207b05))

- **errors**: Keep business text from disabling agent retries
  ([#254](https://github.com/UiPath/coder_eval/pull/254),
  [`1292bd0`](https://github.com/UiPath/coder_eval/commit/1292bd0126dba6c997e9bcdeac7128f0b1b8e124))

- **errors**: Prefer provider metadata over business prose
  ([#254](https://github.com/UiPath/coder_eval/pull/254),
  [`1292bd0`](https://github.com/UiPath/coder_eval/commit/1292bd0126dba6c997e9bcdeac7128f0b1b8e124))

- **errors**: Prioritize specific provider denials over transport status
  ([#254](https://github.com/UiPath/coder_eval/pull/254),
  [`1292bd0`](https://github.com/UiPath/coder_eval/commit/1292bd0126dba6c997e9bcdeac7128f0b1b8e124))

- **errors**: Recognize complete Vertex quota metrics
  ([#254](https://github.com/UiPath/coder_eval/pull/254),
  [`1292bd0`](https://github.com/UiPath/coder_eval/commit/1292bd0126dba6c997e9bcdeac7128f0b1b8e124))

- **evalboard**: Final review round for the Task failure analysis
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: One fetch path for doctor patches; kill switch covers /api/file
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Owner review round for the Task failure analysis
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Review round for the redesigned Task failure analysis
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Review round for the Task Failure Analysis panel
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **pricing**: Add GPT-6.1 Terra, and GPT-6.1 Sol and Terra under Delegate's ids
  ([#263](https://github.com/UiPath/coder_eval/pull/263),
  [`05bab86`](https://github.com/UiPath/coder_eval/commit/05bab863e87f579c15441742a39ceeb055d34117))

- **pricing**: Strip the Bedrock version suffix before the rate lookup
  ([#249](https://github.com/UiPath/coder_eval/pull/249),
  [`d2b55b4`](https://github.com/UiPath/coder_eval/commit/d2b55b401f678ae5e35308142390299434338ca2))

- **reports**: Count unscored rows as 0.0 in run.md's Avg Reliability Score
  ([#257](https://github.com/UiPath/coder_eval/pull/257),
  [`4c88931`](https://github.com/UiPath/coder_eval/commit/4c88931abf04f66b8e988e5205d0dd1da39d9174))

- **reports**: Hide run.md's score when nothing was measured, share one mean
  ([#257](https://github.com/UiPath/coder_eval/pull/257),
  [`4c88931`](https://github.com/UiPath/coder_eval/commit/4c88931abf04f66b8e988e5205d0dd1da39d9174))

- **skillsbench**: Reject incomplete court forms
  ([#260](https://github.com/UiPath/coder_eval/pull/260),
  [`23677d3`](https://github.com/UiPath/coder_eval/commit/23677d320ea74819d51d098c71613789f5e5d870))

### Chores

- **deps**: Bump opentelemetry to 1.45.2 for CVE-2026-126360
  ([#259](https://github.com/UiPath/coder_eval/pull/259),
  [`715fad7`](https://github.com/UiPath/coder_eval/commit/715fad733d81f44b6560c7eb701a26e8404ac0ec))

### Documentation

- Point the task guide at agent.tool_output_token_limit
  ([#267](https://github.com/UiPath/coder_eval/pull/267),
  [`15410bb`](https://github.com/UiPath/coder_eval/commit/15410bb502cd40aad9548fd23acfcedef78279b6))

- **codex**: 2/4 — document the app-server provider seam and the -32600 symptom
  ([#259](https://github.com/UiPath/coder_eval/pull/259),
  [`715fad7`](https://github.com/UiPath/coder_eval/commit/715fad733d81f44b6560c7eb701a26e8404ac0ec))

- **codex**: Note that pre-cap records reload with the 10000 default
  ([#267](https://github.com/UiPath/coder_eval/pull/267),
  [`15410bb`](https://github.com/UiPath/coder_eval/commit/15410bb502cd40aad9548fd23acfcedef78279b6))

- **readme**: Add a BibTeX citation ([#258](https://github.com/UiPath/coder_eval/pull/258),
  [`56c7570`](https://github.com/UiPath/coder_eval/commit/56c7570139f5ffaaa02dd06be750ce9f7f221cf9))

### Features

- **agents**: One sdk_options.effort for Codex, OpenCode and Antigravity
  ([#269](https://github.com/UiPath/coder_eval/pull/269),
  [`cec769e`](https://github.com/UiPath/coder_eval/commit/cec769efdfeb3c82d6e20e0d488a57ee3205070e))

- **agents**: Take sdk_options.effort on OpenCode and Antigravity
  ([#269](https://github.com/UiPath/coder_eval/pull/269),
  [`cec769e`](https://github.com/UiPath/coder_eval/commit/cec769efdfeb3c82d6e20e0d488a57ee3205070e))

- **codex**: Pass sdk_options.effort as model_reasoning_effort
  ([#269](https://github.com/UiPath/coder_eval/pull/269),
  [`cec769e`](https://github.com/UiPath/coder_eval/commit/cec769efdfeb3c82d6e20e0d488a57ee3205070e))

- **codex**: Pin an explicit tool output cap, default 10000 tokens
  ([#267](https://github.com/UiPath/coder_eval/pull/267),
  [`15410bb`](https://github.com/UiPath/coder_eval/commit/15410bb502cd40aad9548fd23acfcedef78279b6))

- **evalboard**: "PR with fix" and "Proposed PR" rows on task cards
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Accept pr_checks head_sha and show the short sha with the evidence
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: One Task failure analysis panel; say failed, not errors
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Order skill accordions by proposed PRs ready, then failures
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: PR with fix links real PRs; cards show only fixing PRs; no costs
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Sort task cards by proposed PR ready, then fix candidates
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Task failure analysis as a collapsed block shaped like the doctor's page
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Task Failure Analysis panel from the skill-doctor report
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

- **evalboard**: Third-party PR rows from the doctor's fixed_by_pr and pr_checks
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

### Refactoring

- **evalboard**: Share the fence scanner, test the panel choice, label counts apart
  ([#264](https://github.com/UiPath/coder_eval/pull/264),
  [`803f2d3`](https://github.com/UiPath/coder_eval/commit/803f2d346a8df37042ad2d64f310be020f3c335b))

### Testing

- **codex**: Catch Exception, not BaseException, in the binary-test worker
  ([#259](https://github.com/UiPath/coder_eval/pull/259),
  [`715fad7`](https://github.com/UiPath/coder_eval/commit/715fad733d81f44b6560c7eb701a26e8404ac0ec))


## v0.12.18 (2026-11-09)

### Bug Fixes

- **deps**: Cap typer below 0.29 ([#255](https://github.com/UiPath/coder_eval/pull/255),
  [`bf4e638`](https://github.com/UiPath/coder_eval/commit/bf4e6382eb1eed65243ff26253f50caf6b8bb89b))

- **evalboard**: Keep a null arm pass rate null and cap Series run.json loads
  ([#255](https://github.com/UiPath/coder_eval/pull/255),
  [`bf4e638`](https://github.com/UiPath/coder_eval/commit/bf4e6382eb1eed65243ff26253f50caf6b8bb89b))

### Features

- **evalboard**: Add a Scheduled tab with per-pipeline trends and fold Scribe into it
  ([#255](https://github.com/UiPath/coder_eval/pull/255),
  [`bf4e638`](https://github.com/UiPath/coder_eval/commit/bf4e6382eb1eed65243ff26253f50caf6b8bb89b))

- **evalboard**: Add a Studio Web badge and keep the front-page cache warm
  ([#251](https://github.com/UiPath/coder_eval/pull/251),
  [`68cd17f`](https://github.com/UiPath/coder_eval/commit/68cd17f3ca19c9de3f7f435a2351ec9e3c1b8467))

- **evalboard**: Add the Series tab ([#255](https://github.com/UiPath/coder_eval/pull/255),
  [`bf4e638`](https://github.com/UiPath/coder_eval/commit/bf4e6382eb1eed65243ff26253f50caf6b8bb89b))

- **evalboard**: Draw the Studio Web badge in the UiPath logo's orange outline style
  ([#251](https://github.com/UiPath/coder_eval/pull/251),
  [`68cd17f`](https://github.com/UiPath/coder_eval/commit/68cd17f3ca19c9de3f7f435a2351ec9e3c1b8467))

- **evalboard**: Give Studio Web runs their own harness badge
  ([#251](https://github.com/UiPath/coder_eval/pull/251),
  [`68cd17f`](https://github.com/UiPath/coder_eval/commit/68cd17f3ca19c9de3f7f435a2351ec9e3c1b8467))

- **evalboard**: Point the Ad-hoc list and Scribe at the Series tab and warm /series
  ([#255](https://github.com/UiPath/coder_eval/pull/255),
  [`bf4e638`](https://github.com/UiPath/coder_eval/commit/bf4e6382eb1eed65243ff26253f50caf6b8bb89b))

- **evalboard**: Read series and excluded from meta.json and drop series runs from the Ad-hoc list
  ([#255](https://github.com/UiPath/coder_eval/pull/255),
  [`bf4e638`](https://github.com/UiPath/coder_eval/commit/bf4e6382eb1eed65243ff26253f50caf6b8bb89b))

- **evalboard**: Rename the nav tabs, fold Scribe into Scheduled, link runs to their trend
  ([#255](https://github.com/UiPath/coder_eval/pull/255),
  [`bf4e638`](https://github.com/UiPath/coder_eval/commit/bf4e6382eb1eed65243ff26253f50caf6b8bb89b))

- **evalboard**: Simplify the Series index and drop hand-copied schedules
  ([#255](https://github.com/UiPath/coder_eval/pull/255),
  [`bf4e638`](https://github.com/UiPath/coder_eval/commit/bf4e6382eb1eed65243ff26253f50caf6b8bb89b))

- **evalboard**: Warm the front-page cache in the background
  ([#251](https://github.com/UiPath/coder_eval/pull/251),
  [`68cd17f`](https://github.com/UiPath/coder_eval/commit/68cd17f3ca19c9de3f7f435a2351ec9e3c1b8467))


## v0.12.17 (2026-11-06)

### Bug Fixes

- Address grading recovery before-merge feedback
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Align Delegate smoke prompt with automation use
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Make grading failure and budget returns explicit
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Preserve execution facts during grading recovery
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Preserve logical turn identity across retries
  ([#250](https://github.com/UiPath/coder_eval/pull/250),
  [`291ac2a`](https://github.com/UiPath/coder_eval/commit/291ac2a7cf7b01ec348f1cc141df7f349df94df3))

- Recover grading errors without erasing execution failures
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Recover grading failures without replaying agents
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Reject scripted prompt overrides and derive dialog length
  ([#246](https://github.com/UiPath/coder_eval/pull/246),
  [`51f4ab3`](https://github.com/UiPath/coder_eval/commit/51f4ab3cd78d9b993aa6043b6216f2ee1b56f45d))

- Require patched oauthlib dependency ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Separate grading attempts from execution facts
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Skip budget grading when grading is disabled
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- **deps**: Bump filelock to 4.2.4 for pip-audit
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **deps**: Bump filelock, litellm, msgpack, oauthlib, virtualenv for new CVEs
  ([#240](https://github.com/UiPath/coder_eval/pull/240),
  [`e8904d9`](https://github.com/UiPath/coder_eval/commit/e8904d9bf60613496f4b83c4394233ae774c082f))

- **deps**: Bump pyasn1 to 0.6.5 for four High advisories
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- **deps**: Bump pyasn1 to 0.6.5 for four High advisories
  ([#247](https://github.com/UiPath/coder_eval/pull/247),
  [`48791f6`](https://github.com/UiPath/coder_eval/commit/48791f6af01f389f811111def212bdf34400cb4d))

- **deps**: Bump pyasn1 to 0.6.5 for four High advisories
  ([#246](https://github.com/UiPath/coder_eval/pull/246),
  [`51f4ab3`](https://github.com/UiPath/coder_eval/commit/51f4ab3cd78d9b993aa6043b6216f2ee1b56f45d))

- **deps**: Bump urllib3 to 2.8.0 and virtualenv to 21.7.13 for pip-audit
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **deps**: Bump virtualenv to 21.14.13 for osv-scanner
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Accept only bridge for grading_network and refuse a stray grading allowlist
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Allow only the model hosts each llm_only task uses
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Code review fixes for network: llm_only
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Keep the row status on refused grading hosts and harden the grading handshake
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Let a re-grade replace the recorded grading denials
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Make the egress probe's model-host check work on every harness
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Reclaim leaked egress networks and report hosts refused during grading
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Suppress the grading watcher's own cancel without an empty except
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **evalboard**: Fold delegate-sdk into the delegate harness
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

- **evalboard**: Guard harness lookups against Object.prototype keys
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

- **evalboard**: Keep criterion defaults for rows without the fields
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

- **reports**: Gate judge cards on the result class and fix a vacuous token test
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

- **samples**: Address review on 3d-scan-calc verifier
  ([#237](https://github.com/UiPath/coder_eval/pull/237),
  [`021534c`](https://github.com/UiPath/coder_eval/commit/021534ce3272dbbbcb0c8b61506559e696b71d1b))

- **samples**: Grade 3d-scan-calc against fixed expected values
  ([#237](https://github.com/UiPath/coder_eval/pull/237),
  [`021534c`](https://github.com/UiPath/coder_eval/commit/021534ce3272dbbbcb0c8b61506559e696b71d1b))

- **simulation**: Export DialogUser as a plain alias for CodeQL
  ([#246](https://github.com/UiPath/coder_eval/pull/246),
  [`51f4ab3`](https://github.com/UiPath/coder_eval/commit/51f4ab3cd78d9b993aa6043b6216f2ee1b56f45d))

- **simulation**: Retain exhaustion facts and expand scripted dataset turns
  ([#246](https://github.com/UiPath/coder_eval/pull/246),
  [`51f4ab3`](https://github.com/UiPath/coder_eval/commit/51f4ab3cd78d9b993aa6043b6216f2ee1b56f45d))

### Build System

- **deps**: Bump opentelemetry to 1.45.1 for CVE-2026-114603
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

### Chores

- **docker**: Remove redundant parts of the llm_only change
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

### Documentation

- Fix text that still describes removed fallbacks
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

- Remove text that still describes removed fallbacks
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

- **docker**: 5/5 — document network: llm_only and add a negative egress task
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Record the OpenCode and Pi llm_only runs
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **tasks**: List docker_egress_llm_only among the smoke members
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

### Features

- Configure whole-turn agent retry limits ([#247](https://github.com/UiPath/coder_eval/pull/247),
  [`48791f6`](https://github.com/UiPath/coder_eval/commit/48791f6af01f389f811111def212bdf34400cb4d))

- **docker**: 1/5 — add network: llm_only and egress_allowlist to DockerDriverConfig
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: 2/5 — add the stdlib-only egress proxy for network: llm_only
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: 3/5 — derive the llm_only egress allowlist on the host
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: 4/5 — run llm_only containers behind a per-task egress sidecar
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Add network: llm_only with a separate grading allowlist
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Give grading its own egress allowlist under network: llm_only
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **simulation**: Add scripted user turns (simulation.turns)
  ([#246](https://github.com/UiPath/coder_eval/pull/246),
  [`51f4ab3`](https://github.com/UiPath/coder_eval/commit/51f4ab3cd78d9b993aa6043b6216f2ee1b56f45d))

### Refactoring

- Drop run-format fallbacks no recent run needs
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

- Fold delegate-sdk into delegate, drop run-format fallbacks older than 30 days
  ([#235](https://github.com/UiPath/coder_eval/pull/235),
  [`a253f34`](https://github.com/UiPath/coder_eval/commit/a253f3478ac0f51aa9bcd200237807f24d7650b3))

### Testing

- Avoid retry backoff in grading provenance fixtures
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- Preserve unmeasured scores and Windows event loops
  ([#248](https://github.com/UiPath/coder_eval/pull/248),
  [`bc45225`](https://github.com/UiPath/coder_eval/commit/bc45225fe4b836ae9376a66fc5864f5b49e6851f))

- **docker**: Consolidate the egress tests ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Keep side effects out of asserts in the egress runner tests
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Make the bad-region setup-error test independent of local credentials
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **docker**: Resolve the CodeQL alerts in the egress tests
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **tasks**: Add a thorough egress probe task for network: llm_only
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))

- **tasks**: Probe the LiteLLM model host in the egress task
  ([#239](https://github.com/UiPath/coder_eval/pull/239),
  [`484c3d5`](https://github.com/UiPath/coder_eval/commit/484c3d5db6434392ba8baa60378f3f900d7d0924))


## v0.12.16 (2026-10-21)

### Bug Fixes

- **codex**: Crash a turn codex ended as failed instead of grading it
  ([#230](https://github.com/UiPath/coder_eval/pull/230),
  [`30c62ce`](https://github.com/UiPath/coder_eval/commit/30c62ce212efd1bf517332497422327cf34bf7a7))


## v0.12.15 (2026-10-21)

### Bug Fixes

- **codex**: Match a multi-line command record to its exec script
  ([#227](https://github.com/UiPath/coder_eval/pull/227),
  [`b3242f9`](https://github.com/UiPath/coder_eval/commit/b3242f97540ac743c8c159b479a77bcac05809a7))

- **codex**: Read a sub-agent's commands from its rollout records
  ([#227](https://github.com/UiPath/coder_eval/pull/227),
  [`b3242f9`](https://github.com/UiPath/coder_eval/commit/b3242f97540ac743c8c159b479a77bcac05809a7))

- **codex**: Recover v2 sub-agent tool calls ([#227](https://github.com/UiPath/coder_eval/pull/227),
  [`b3242f9`](https://github.com/UiPath/coder_eval/commit/b3242f97540ac743c8c159b479a77bcac05809a7))

- **deps**: Bump aiohttp 3.14.3 -> 3.14.4 for CVE-2026-111063 and CVE-2026-111064
  ([#227](https://github.com/UiPath/coder_eval/pull/227),
  [`b3242f9`](https://github.com/UiPath/coder_eval/commit/b3242f97540ac743c8c159b479a77bcac05809a7))

- **deps**: Bump certifi and virtualenv to clear pip-audit advisories
  ([#232](https://github.com/UiPath/coder_eval/pull/232),
  [`7628641`](https://github.com/UiPath/coder_eval/commit/7628641e42a743dc85dc8299178ea87297bb07e2))

- **deps**: Bump mcp 1.28.1 -> 1.30.0 for CVE-2026-59951
  ([#228](https://github.com/UiPath/coder_eval/pull/228),
  [`ea0e436`](https://github.com/UiPath/coder_eval/commit/ea0e436ec736f5bece0ed460f7f4c854de106d96))

- **deps**: Bump next to 15.5.28 (Next.js security update, Oct 14 2026)
  ([#226](https://github.com/UiPath/coder_eval/pull/226),
  [`872f857`](https://github.com/UiPath/coder_eval/commit/872f85764ad4f4d07c9b0659ee17941df0a3b9c9))

- **deps**: Bump next to patched release (Next.js security update, Oct 14 2026)
  ([#226](https://github.com/UiPath/coder_eval/pull/226),
  [`872f857`](https://github.com/UiPath/coder_eval/commit/872f85764ad4f4d07c9b0659ee17941df0a3b9c9))

- **deps**: Pin evalboard sharp to 0.35.5 and clear prod audit findings
  ([#226](https://github.com/UiPath/coder_eval/pull/226),
  [`872f857`](https://github.com/UiPath/coder_eval/commit/872f85764ad4f4d07c9b0659ee17941df0a3b9c9))

- **docker**: Pin uv in the agent image — 0.12.11+ copies cross-fs ~40x slower
  ([#209](https://github.com/UiPath/coder_eval/pull/209),
  [`634005d`](https://github.com/UiPath/coder_eval/commit/634005d2f0ee1848d96d08f080e79cf2bd43d56e))


## v0.12.14 (2026-10-15)

### Bug Fixes

- **codex**: Copy skills into .agents/skills instead of symlinking
  ([#225](https://github.com/UiPath/coder_eval/pull/225),
  [`1895a2c`](https://github.com/UiPath/coder_eval/commit/1895a2cfb0c2f0d8a171b2e445b0b034440209b2))


## v0.12.13 (2026-10-13)

### Bug Fixes

- **agent**: Address the context_window review
  ([#219](https://github.com/UiPath/coder_eval/pull/219),
  [`ae02485`](https://github.com/UiPath/coder_eval/commit/ae02485a7a21944e2ee15a0f72131def5f2e425a))

- **agents**: Count Delegate batched tool calls once under max_turns and stamp turns off one
  TurnClock ([#222](https://github.com/UiPath/coder_eval/pull/222),
  [`db2067e`](https://github.com/UiPath/coder_eval/commit/db2067e94e458796c10cfe5f2b0c0383a3c8db03))

- **claude-code**: Book only the turn's own usage on a resumed session
  ([#221](https://github.com/UiPath/coder_eval/pull/221),
  [`c9456e5`](https://github.com/UiPath/coder_eval/commit/c9456e58b49174c29f48577507f249eb9e98a94b))

- **delegate**: Count a batched reply's tools as one model call under max_turns
  ([#222](https://github.com/UiPath/coder_eval/pull/222),
  [`db2067e`](https://github.com/UiPath/coder_eval/commit/db2067e94e458796c10cfe5f2b0c0383a3c8db03))

- **delegate**: Keep the max_turns count in one place and warn when it drifts
  ([#222](https://github.com/UiPath/coder_eval/pull/222),
  [`db2067e`](https://github.com/UiPath/coder_eval/commit/db2067e94e458796c10cfe5f2b0c0383a3c8db03))

- **delegate**: Stamp the whole turn off one TurnClock
  ([#222](https://github.com/UiPath/coder_eval/pull/222),
  [`db2067e`](https://github.com/UiPath/coder_eval/commit/db2067e94e458796c10cfe5f2b0c0383a3c8db03))

- **pricing**: Add Haiku 5.5, Sonnet 5.5 and GPT-6.1 Sol, re-verify every row
  ([#220](https://github.com/UiPath/coder_eval/pull/220),
  [`b3ae960`](https://github.com/UiPath/coder_eval/commit/b3ae96033d32f3e88bff68a15219e85372762220))

### Chores

- **no-mistakes/document**: Name Delegate among the TurnClock harnesses in timing docs
  ([#222](https://github.com/UiPath/coder_eval/pull/222),
  [`db2067e`](https://github.com/UiPath/coder_eval/commit/db2067e94e458796c10cfe5f2b0c0383a3c8db03))

### Documentation

- **delegate**: Count the six Delegate golden-master scenarios in the notes
  ([#222](https://github.com/UiPath/coder_eval/pull/222),
  [`db2067e`](https://github.com/UiPath/coder_eval/commit/db2067e94e458796c10cfe5f2b0c0383a3c8db03))

- **delegate**: Document the tool-only cut race and relax the live test count
  ([#222](https://github.com/UiPath/coder_eval/pull/222),
  [`db2067e`](https://github.com/UiPath/coder_eval/commit/db2067e94e458796c10cfe5f2b0c0383a3c8db03))

### Features

- **agent**: Cap Pi's context window with agent.context_window
  ([#219](https://github.com/UiPath/coder_eval/pull/219),
  [`ae02485`](https://github.com/UiPath/coder_eval/commit/ae02485a7a21944e2ee15a0f72131def5f2e425a))

- **agent**: Cap the agent's context window with agent.context_window
  ([#219](https://github.com/UiPath/coder_eval/pull/219),
  [`ae02485`](https://github.com/UiPath/coder_eval/commit/ae02485a7a21944e2ee15a0f72131def5f2e425a))


## v0.12.12 (2026-10-06)

### Bug Fixes

- **delegate**: Categorize WAF blocks, SSE connect timeouts and session conflicts
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Keep a non-retryable init error terminal on a respawn
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Keep the conversation on a session conflict after a finished turn
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Keep the LLMGW_* secret out of agent shells when a token file is set
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Keep the usage of the calls under a max_turns cut
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Keep tool rows whose result has no open call
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Let the init keys coder_eval owns win over sdk_options
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Make crash retry independent of the stderr tail
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Match an init 401/403 as a whole word
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Record an interrupted tool as an error, not a success
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Record no host for a DELEGATE_BACKEND_URL that does not parse
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Record the SDK's LoadSkill call as the canonical Skill call
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Reject an sdk_options.effort that is not a string
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **deps**: Bump multidict 6.7.1 -> 6.9.1 for CVE-2026-104874
  ([#218](https://github.com/UiPath/coder_eval/pull/218),
  [`2fc1ae0`](https://github.com/UiPath/coder_eval/commit/2fc1ae0bc5013da6f9d4f4215d756b27f69c0d80))

- **errors**: Match an HTTP status code in an error message as a whole word
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

### Chores

- **delegate**: Require @uipath/delegate-stdio 1.203.0
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

### Continuous Integration

- **delegate**: Add temporary shell probes to the Delegate live job
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Remove the temporary shell probes
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Replace the shell probes with an auth/host A/B/C probe
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

### Documentation

- Say that the sdk_options keys and record depend on the agent type
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Describe the host env scrub as defense in depth
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **notes**: Shorten the Delegate agent section
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

### Features

- **delegate**: Drive the public @uipath/delegate-stdio host
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Drive the public @uipath/delegate-stdio host [PILOT-7854]
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Find a global delegate-stdio install; rename DELEGATE_SDK_PATH to
  DELEGATE_STDIO_PATH ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Read the delegate-stdio host's own env var names; route effort through sdk_options
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **delegate**: Send auth to the host as an init option; read the DELEGATE_* names again
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **reports**: Report agent wall and grading separately from end-to-end latency
  ([#213](https://github.com/UiPath/coder_eval/pull/213),
  [`b806791`](https://github.com/UiPath/coder_eval/commit/b806791cd4ebd5e3e026d20ee5acac925b750106))

### Testing

- **delegate**: Show the host's results when the live shell check fails
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **golden**: Add Delegate golden-master scenarios
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **golden**: Give the Delegate golden-coverage exemption a true reason
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))

- **overrides**: Pin the sdk_options guard on the registry, not its contents
  ([#207](https://github.com/UiPath/coder_eval/pull/207),
  [`abc24e8`](https://github.com/UiPath/coder_eval/commit/abc24e8d518cacd09dac36b43f63fb0bb3d3fc21))


## v0.12.11 (2026-10-05)

### Bug Fixes

- **antigravity**: Bound the background poll by the deadline alone when a timeout is set
  ([#216](https://github.com/UiPath/coder_eval/pull/216),
  [`de361f9`](https://github.com/UiPath/coder_eval/commit/de361f979657c68452286da6982d1d67a2fa98c7))

- **antigravity**: Keep a tool allowlist within the harness default toolset
  ([#216](https://github.com/UiPath/coder_eval/pull/216),
  [`de361f9`](https://github.com/UiPath/coder_eval/commit/de361f979657c68452286da6982d1d67a2fa98c7))

- **antigravity**: Keep schedule enabled under a tool allowlist
  ([#216](https://github.com/UiPath/coder_eval/pull/216),
  [`de361f9`](https://github.com/UiPath/coder_eval/commit/de361f979657c68452286da6982d1d67a2fa98c7))

- **antigravity**: Keep start_subagent on and deny withheld subagents by policy
  ([#216](https://github.com/UiPath/coder_eval/pull/216),
  [`de361f9`](https://github.com/UiPath/coder_eval/commit/de361f979657c68452286da6982d1d67a2fa98c7))

- **antigravity**: Restore Gemini's background-job waiting under a tool allowlist
  ([#216](https://github.com/UiPath/coder_eval/pull/216),
  [`de361f9`](https://github.com/UiPath/coder_eval/commit/de361f979657c68452286da6982d1d67a2fa98c7))

### Documentation

- **antigravity**: State what keeping start_subagent on does and does not fix
  ([#216](https://github.com/UiPath/coder_eval/pull/216),
  [`de361f9`](https://github.com/UiPath/coder_eval/commit/de361f979657c68452286da6982d1d67a2fa98c7))

### Features

- **evalboard**: Treat .dmn as a deliverable kind
  ([#217](https://github.com/UiPath/coder_eval/pull/217),
  [`7161fc8`](https://github.com/UiPath/coder_eval/commit/7161fc8a11624662fbf6e3f24d6b468fed99c453))


## v0.12.10 (2026-10-03)

### Bug Fixes

- **antigravity**: Enforce tool lists, non-interactive commands, bounded polling
  ([#215](https://github.com/UiPath/coder_eval/pull/215),
  [`7a5a4d0`](https://github.com/UiPath/coder_eval/commit/7a5a4d03ff962b7e47a10c28051b0ca286e2a046))

- **cli-called**: Report a zero-match max_count: 0 guard as unproven
  ([#205](https://github.com/UiPath/coder_eval/pull/205),
  [`33bc3d7`](https://github.com/UiPath/coder_eval/commit/33bc3d70bd988a522801d75900aeb53ef8400225))

### Chores

- **deps**: Bump urllib3 2.8.0 and virtualenv 21.14.2 to clear pip-audit
  ([#215](https://github.com/UiPath/coder_eval/pull/215),
  [`7a5a4d0`](https://github.com/UiPath/coder_eval/commit/7a5a4d03ff962b7e47a10c28051b0ca286e2a046))


## v0.12.9 (2026-09-29)

### Bug Fixes

- **docker**: Mount plugins at /coder_eval/plugins/<i> and point the staged task there
  ([#206](https://github.com/UiPath/coder_eval/pull/206),
  [`03808c0`](https://github.com/UiPath/coder_eval/commit/03808c084cb28d72e5723a2e9fc30c714f398d14))

- **docker**: Mount plugins at /work/plugins/<i> and point the staged task there
  ([#206](https://github.com/UiPath/coder_eval/pull/206),
  [`03808c0`](https://github.com/UiPath/coder_eval/commit/03808c084cb28d72e5723a2e9fc30c714f398d14))

### Chores

- **deps**: Bump pyjwt to 2.15.1 and ignore oauthlib CVE-2026-49265
  ([#206](https://github.com/UiPath/coder_eval/pull/206),
  [`03808c0`](https://github.com/UiPath/coder_eval/commit/03808c084cb28d72e5723a2e9fc30c714f398d14))

- **deps**: Ignore oauthlib CVE-2026-49264 and drop the stale pyjwt ignore
  ([#206](https://github.com/UiPath/coder_eval/pull/206),
  [`03808c0`](https://github.com/UiPath/coder_eval/commit/03808c084cb28d72e5723a2e9fc30c714f398d14))

### Refactoring

- **docker**: Mount plugins under /work/plugins, not /coder_eval/plugins
  ([#206](https://github.com/UiPath/coder_eval/pull/206),
  [`03808c0`](https://github.com/UiPath/coder_eval/commit/03808c084cb28d72e5723a2e9fc30c714f398d14))


## v0.12.8 (2026-09-29)

### Bug Fixes

- Also delete context.json in-container (source_yaml leaked criteria)
  ([#179](https://github.com/UiPath/coder_eval/pull/179),
  [`ddf63e9`](https://github.com/UiPath/coder_eval/commit/ddf63e9b356a6c40a83ca5771a3ffd3a1e8dfd68))

- **anti-cheat**: Apply multi-model review findings M1/M2/M3 + doc drift
  ([#179](https://github.com/UiPath/coder_eval/pull/179),
  [`ddf63e9`](https://github.com/UiPath/coder_eval/commit/ddf63e9b356a6c40a83ca5771a3ffd3a1e8dfd68))

- **anti-cheat**: Apply review Low findings L1/L2/L3
  ([#179](https://github.com/UiPath/coder_eval/pull/179),
  [`ddf63e9`](https://github.com/UiPath/coder_eval/commit/ddf63e9b356a6c40a83ca5771a3ffd3a1e8dfd68))

- **antigravity**: Read token usage from the conversation, not the Step
  ([#201](https://github.com/UiPath/coder_eval/pull/201),
  [`101bb5c`](https://github.com/UiPath/coder_eval/commit/101bb5c85c5af97f8027388611dd70e7e7e0ecc8))

- **codex**: Record provider error notifications on the turn
  ([#203](https://github.com/UiPath/coder_eval/pull/203),
  [`894f742`](https://github.com/UiPath/coder_eval/commit/894f74282c8f32918cc995fb4b2517f8984c4ed2))

- **docker**: Close two driver:docker channels that leaked grading material to the agent
  ([#179](https://github.com/UiPath/coder_eval/pull/179),
  [`ddf63e9`](https://github.com/UiPath/coder_eval/commit/ddf63e9b356a6c40a83ca5771a3ffd3a1e8dfd68))

- **simulation**: Send the simulated user's utterance, not its tagged transcript
  ([#204](https://github.com/UiPath/coder_eval/pull/204),
  [`ffb9a81`](https://github.com/UiPath/coder_eval/commit/ffb9a8198a1af73904fabb0c8b3251a978351ab0))

### Documentation

- **harness**: Log deferred Low findings from anti-cheat review
  ([#179](https://github.com/UiPath/coder_eval/pull/179),
  [`ddf63e9`](https://github.com/UiPath/coder_eval/commit/ddf63e9b356a6c40a83ca5771a3ffd3a1e8dfd68))

### Features

- **lint**: 3/3 — CE065 flags eval material inside a skill dir
  ([#179](https://github.com/UiPath/coder_eval/pull/179),
  [`ddf63e9`](https://github.com/UiPath/coder_eval/commit/ddf63e9b356a6c40a83ca5771a3ffd3a1e8dfd68))

- **sandbox**: 1/3 — delete staged task.yaml in-container after load (anti-cheat)
  ([#179](https://github.com/UiPath/coder_eval/pull/179),
  [`ddf63e9`](https://github.com/UiPath/coder_eval/commit/ddf63e9b356a6c40a83ca5771a3ffd3a1e8dfd68))

- **sandbox**: 2/3 — allowlist tmpfs-mask of auto-mounted plugin trees
  ([#179](https://github.com/UiPath/coder_eval/pull/179),
  [`ddf63e9`](https://github.com/UiPath/coder_eval/commit/ddf63e9b356a6c40a83ca5771a3ffd3a1e8dfd68))


## v0.12.7 (2026-09-25)

### Bug Fixes

- **criteria**: Search past the 2000-char bound only in Bash commands
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

- **criteria**: Search the whole command in command_executed and bump harness SDKs for Opus 5.5
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

- **criteria**: Search the whole command in command_executed, not just the first 2000 chars
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

- **docs**: Drop the budget-breach trigger, cut read_only to its contract
  ([#197](https://github.com/UiPath/coder_eval/pull/197),
  [`28c846e`](https://github.com/UiPath/coder_eval/commit/28c846ea6858fef04d366d245e5f7b679c2b75a1))

- **evalboard**: List date-named runs flagged adhoc in the Ad-hoc section
  ([#200](https://github.com/UiPath/coder_eval/pull/200),
  [`5bf4a72`](https://github.com/UiPath/coder_eval/commit/5bf4a72693f007e93da678b58e0ddb84fa1bf63c))

- **harbor**: Declare SUPPORTS_ATIF as a ClassVar to match harbor 0.23
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

### Build System

- **deps**: Bump harness SDKs and CLIs to latest
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

- **deps**: Exempt claude-agent-sdk from the 48h package-age gate and take the latest SDK
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

- **deps**: Hold the SDK bump to releases past CI's 48h package-age gate
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

### Continuous Integration

- **harbor**: Exempt claude-agent-sdk from the package-age gate in Harbor E2E
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

### Documentation

- **agents**: Update Pi and Antigravity references for the harness bump
  ([#196](https://github.com/UiPath/coder_eval/pull/196),
  [`3aa2db3`](https://github.com/UiPath/coder_eval/commit/3aa2db30cdb07e47ca2cce98b47385eedb2de9cd))

- **criteria**: Name the budget-breach trigger on the post-failure path
  ([#197](https://github.com/UiPath/coder_eval/pull/197),
  [`28c846e`](https://github.com/UiPath/coder_eval/commit/28c846ea6858fef04d366d245e5f7b679c2b75a1))

### Features

- **criteria**: Let a run_command criterion opt in to post-failure grading
  ([#197](https://github.com/UiPath/coder_eval/pull/197),
  [`28c846e`](https://github.com/UiPath/coder_eval/commit/28c846ea6858fef04d366d245e5f7b679c2b75a1))

- **evalboard**: Count agent time apart from eval overhead, and filter runs by variant
  ([#198](https://github.com/UiPath/coder_eval/pull/198),
  [`b04829c`](https://github.com/UiPath/coder_eval/commit/b04829c4dec86772822a28ef1b3fa7316c1f3c8d))

- **evalboard**: Headline agent time per passed task, not full task wall clock
  ([#198](https://github.com/UiPath/coder_eval/pull/198),
  [`b04829c`](https://github.com/UiPath/coder_eval/commit/b04829c4dec86772822a28ef1b3fa7316c1f3c8d))

- **evalboard**: Show agent time on the run page and filter it by variant
  ([#198](https://github.com/UiPath/coder_eval/pull/198),
  [`b04829c`](https://github.com/UiPath/coder_eval/commit/b04829c4dec86772822a28ef1b3fa7316c1f3c8d))

- **evalboard**: Show summed agent time in the overview window tile
  ([#198](https://github.com/UiPath/coder_eval/pull/198),
  [`b04829c`](https://github.com/UiPath/coder_eval/commit/b04829c4dec86772822a28ef1b3fa7316c1f3c8d))

- **evalboard**: Simplify the task timing strip into one bar and two groups
  ([#198](https://github.com/UiPath/coder_eval/pull/198),
  [`b04829c`](https://github.com/UiPath/coder_eval/commit/b04829c4dec86772822a28ef1b3fa7316c1f3c8d))

- **evalboard**: Split the task timeline into agent time and eval overhead
  ([#198](https://github.com/UiPath/coder_eval/pull/198),
  [`b04829c`](https://github.com/UiPath/coder_eval/commit/b04829c4dec86772822a28ef1b3fa7316c1f3c8d))


## v0.12.6 (2026-09-23)

### Bug Fixes

- **claude-code**: End a turn the CLI did not cap at max_turns
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **claude-code**: Kill the CLI on a cooperative stop
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **claude-code**: Kill the CLI on a max_turns backstop stop without a turn timeout
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **codex**: End a capped turn before the next call can run a tool
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **delegate**: Count a tool-only reply as a model call
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **delegate**: Keep counting model calls when a tool never returns
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **evalboard**: Compare visible turns, not SDK num_turns, against expected_turns
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **pricing**: Add Opus 5.5 and GPT-6, correct rates that moved publicly
  ([#195](https://github.com/UiPath/coder_eval/pull/195),
  [`11b902f`](https://github.com/UiPath/coder_eval/commit/11b902fa9bc0d307bcab22801dc56523fcc1d92a))

- **run-limits**: Count max_turns as model API calls on every harness
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **run-limits**: Count max_turns as model API calls on every harness and enforce it on claude-code
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **run-limits**: Stop a turn mid-flight once a token or USD budget is crossed
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **simulation**: End a dialog with agent_max_turns when the agent hits its own cap
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

### Documentation

- **parity**: Record the claude-code max_turns backstop
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))

- **run-limits**: Say max_turns restarts per iteration and expected_turns counts tool calls
  ([#194](https://github.com/UiPath/coder_eval/pull/194),
  [`17fb10f`](https://github.com/UiPath/coder_eval/commit/17fb10f1250b23df0aa80d33e568996b892711dd))


## v0.12.5 (2026-09-22)

### Bug Fixes

- **agents**: Address PR #191 code review findings on the Delegate agent
  ([#191](https://github.com/UiPath/coder_eval/pull/191),
  [`b5d8ba8`](https://github.com/UiPath/coder_eval/commit/b5d8ba8b9cecbb7847628d7d2ef88612a10aed73))

- **agents**: Delegate token usage was silently zero on every live turn
  ([#191](https://github.com/UiPath/coder_eval/pull/191),
  [`b5d8ba8`](https://github.com/UiPath/coder_eval/commit/b5d8ba8b9cecbb7847628d7d2ef88612a10aed73))

- **criteria**: Close scoring-integrity and credential-disclosure gaps in system_one_judge
  ([#192](https://github.com/UiPath/coder_eval/pull/192),
  [`f3db499`](https://github.com/UiPath/coder_eval/commit/f3db4997e042d969494e6eaaf7bcb7da1c039b26))

### Code Style

- **criteria**: Use deferred annotations in system_one_judge so the TYPE_CHECKING import reads as
  used ([#192](https://github.com/UiPath/coder_eval/pull/192),
  [`f3db499`](https://github.com/UiPath/coder_eval/commit/f3db4997e042d969494e6eaaf7bcb7da1c039b26))

### Features

- **agents**: Port the Delegate agent as a built-in
  ([#191](https://github.com/UiPath/coder_eval/pull/191),
  [`b5d8ba8`](https://github.com/UiPath/coder_eval/commit/b5d8ba8b9cecbb7847628d7d2ef88612a10aed73))

- **agents**: Port the Delegate agent from coder_eval_uipath as a built-in
  ([#191](https://github.com/UiPath/coder_eval/pull/191),
  [`b5d8ba8`](https://github.com/UiPath/coder_eval/commit/b5d8ba8b9cecbb7847628d7d2ef88612a10aed73))

- **criteria**: Add system_one_judge, a typed-rubric grader on a System One model
  ([#192](https://github.com/UiPath/coder_eval/pull/192),
  [`f3db499`](https://github.com/UiPath/coder_eval/commit/f3db4997e042d969494e6eaaf7bcb7da1c039b26))


## v0.12.4 (2026-09-18)

### Bug Fixes

- **ci**: Silence bandit B108 on the throwaway Harbor run-dir path
  ([#189](https://github.com/UiPath/coder_eval/pull/189),
  [`db7f27c`](https://github.com/UiPath/coder_eval/commit/db7f27c7137fdb173c71948af8ec0389becd84e9))

- **orchestration**: Close blockers from the dir-template review round 2
  ([#189](https://github.com/UiPath/coder_eval/pull/189),
  [`db7f27c`](https://github.com/UiPath/coder_eval/commit/db7f27c7137fdb173c71948af8ec0389becd84e9))

- **orchestration**: Close code-review gaps in the dir-template split
  ([#189](https://github.com/UiPath/coder_eval/pull/189),
  [`db7f27c`](https://github.com/UiPath/coder_eval/commit/db7f27c7137fdb173c71948af8ec0389becd84e9))

### Features

- **orchestration**: Describe the run layout as two independent directory templates
  ([#189](https://github.com/UiPath/coder_eval/pull/189),
  [`db7f27c`](https://github.com/UiPath/coder_eval/commit/db7f27c7137fdb173c71948af8ec0389becd84e9))


## v0.12.3 (2026-09-17)

### Bug Fixes

- Code review fixes for container-contract-and-command-surface
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- Code review fixes for tests-slim-prose ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **docs**: Wrap an over-long line in the CE063 docstring
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **harbor**: Allow touch's absolute-path form in trajectory_criteria
  ([#187](https://github.com/UiPath/coder_eval/pull/187),
  [`3addf46`](https://github.com/UiPath/coder_eval/commit/3addf4660fd3318e2fb6167c851116c57639b559))

- **harbor**: Reject --resume with --workspace-dir, sync design notes
  ([#186](https://github.com/UiPath/coder_eval/pull/186),
  [`c9b96a8`](https://github.com/UiPath/coder_eval/commit/c9b96a80086b16fbec816b9dc01117d1d9cab4a6))

- **harbor**: Remove the Write/content ambiguity from trajectory_criteria
  ([#187](https://github.com/UiPath/coder_eval/pull/187),
  [`3addf46`](https://github.com/UiPath/coder_eval/commit/3addf4660fd3318e2fb6167c851116c57639b559))

- **harbor**: Require Harbor E2E on PRs, de-flake trajectory_criteria fixture
  ([#187](https://github.com/UiPath/coder_eval/pull/187),
  [`3addf46`](https://github.com/UiPath/coder_eval/commit/3addf4660fd3318e2fb6167c851116c57639b559))

- **harbor**: Resolve workdir dynamically at run time instead of guessing at export
  ([#182](https://github.com/UiPath/coder_eval/pull/182),
  [`7af839b`](https://github.com/UiPath/coder_eval/commit/7af839b376332c9fee38716a7582248fa59f5ea4))

- **harbor**: Trim packager docstrings under the prose budget
  ([#182](https://github.com/UiPath/coder_eval/pull/182),
  [`7af839b`](https://github.com/UiPath/coder_eval/commit/7af839b376332c9fee38716a7582248fa59f5ea4))

- **lint**: Fail the prose gate cleanly on a missing root, and name the blank-line blind spot
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **lint**: Include untracked files in the prose-only proof
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **lint**: Make the prose-only proof see added directives and reject typos
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **lint**: Point main's exempt-pair test at the repo root
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **sandbox**: Close the adopt() installer-disclosure gap and fix the review's other findings
  ([#187](https://github.com/UiPath/coder_eval/pull/187),
  [`3addf46`](https://github.com/UiPath/coder_eval/commit/3addf4660fd3318e2fb6167c851116c57639b559))

- **sandbox**: Reprovision env_packages that a workspace capture stripped
  ([#187](https://github.com/UiPath/coder_eval/pull/187),
  [`3addf46`](https://github.com/UiPath/coder_eval/commit/3addf4660fd3318e2fb6167c851116c57639b559))

- **sandbox**: Trim adopt()'s re-provisioning comment under the prose budget cap
  ([#187](https://github.com/UiPath/coder_eval/pull/187),
  [`3addf46`](https://github.com/UiPath/coder_eval/commit/3addf4660fd3318e2fb6167c851116c57639b559))

### Continuous Integration

- **harbor**: Zip and upload a failing scenario's full export/+jobs/ tree
  ([#187](https://github.com/UiPath/coder_eval/pull/187),
  [`3addf46`](https://github.com/UiPath/coder_eval/commit/3addf4660fd3318e2fb6167c851116c57639b559))

### Documentation

- Apply main's prose rules to the container-contract branch
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- Record two prose-budget guard gaps the final review found
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **harbor**: Trim two docstrings over the prose budget
  ([#186](https://github.com/UiPath/coder_eval/pull/186),
  [`c9b96a8`](https://github.com/UiPath/coder_eval/commit/c9b96a80086b16fbec816b9dc01117d1d9cab4a6))

- **lint**: Answer review — cut runs off the cap, drop lint-rules.md overlap
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **lint**: Slim the five essays main's reports split brought in
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **tests**: 2/8 — move the CE catalogue from notes/README.md to lint-rules.md
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **tests**: 3/8 — move lint-rule defect stories into notes/lint-rules.md
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **tests**: 4/8 — move doc-surface rule rationale into notes/lint-rules.md
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **tests**: 5/8 — move golden-sensor and bracket-clock rationale into notes
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **tests**: 6/8 — move plain test-module rationale into the subsystem notes
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **tests**: 7/8 — delete HISTORY prose from tests, fix dangling docstring citations
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

### Features

- Give the host→container boundary a contract and fold aggregate into report --rebuild
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- **cli**: 4/6 — replace `aggregate` with `report --rebuild`
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- **evaluate**: 5/6 — refresh the run-level run.json after a detached grade
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- **harbor**: Unblock trajectory-dependent criteria and always allow credentials at export
  ([#186](https://github.com/UiPath/coder_eval/pull/186),
  [`c9b96a8`](https://github.com/UiPath/coder_eval/commit/c9b96a80086b16fbec816b9dc01117d1d9cab4a6))

- **harbor**: Unblock trajectory-dependent criteria, always allow credentials at export
  ([#186](https://github.com/UiPath/coder_eval/pull/186),
  [`c9b96a8`](https://github.com/UiPath/coder_eval/commit/c9b96a80086b16fbec816b9dc01117d1d9cab4a6))

- **isolation**: 1/6 — parse context.json as a ContainerContext contract
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- **isolation**: 2/6 — refuse image skew and assert the container echoed its contract
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- **lint**: 1/8 — scan a _ROOTS tuple in the prose budget
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **lint**: 8/8 — turn the prose budget gate on for tests/
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **lint**: Cap the comment RUN, replacing the per-file comment budget
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **lint**: Gate tests/ on the prose rules, and cap the comment run as well as the file total
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

- **lint**: Keep the file-total comment budget as a backstop under the run cap
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

### Refactoring

- **isolation**: 3/6 — move the docker→tempdir driver rewrite host-side
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- **lint**: Delete CE023, which guards a package that no longer exists
  ([#180](https://github.com/UiPath/coder_eval/pull/180),
  [`a249877`](https://github.com/UiPath/coder_eval/commit/a24987701e40b04126902c53015925bd145285aa))

### Testing

- Guard the contract echo over a maximal sandbox and the Typer-command exemption list
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- **cli**: 6/6 — pin every shared run/execute flag as declared identically
  ([#178](https://github.com/UiPath/coder_eval/pull/178),
  [`2f01c9d`](https://github.com/UiPath/coder_eval/commit/2f01c9d415e332bc856ba1cd5529c9d453c1a1db))

- **harbor**: Dump agent-phase recorded commands on scenario failure
  ([#187](https://github.com/UiPath/coder_eval/pull/187),
  [`3addf46`](https://github.com/UiPath/coder_eval/commit/3addf4660fd3318e2fb6167c851116c57639b559))


## v0.12.2 (2026-09-16)

### Bug Fixes

- Code review fixes for antigravity-message-id
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- Code review fixes for the reports consolidation
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- Code review fixes for the reports-consolidation review fixes
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- Code review fixes for timing-architecture-standardization
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- Code review fixes for turn head/tail timing
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- Code review fixes for turn-timing-consolidation
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- Code review fixes for turn-timing-p0-p3 ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- Reconcile the reports split with main's docs restructure
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- Review pass B — the tool bucket's dash survives the language boundary
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **antigravity**: 1/3 — give every generation a message_id
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **claude-code**: Subtract tool execution from the generation windows
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **docs**: Restore contracts the prose refactor lost or misstated
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **docs**: Restore the qualifier that made each absolute true
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **docs**: Stop asserting a tmpfs mask that no longer exists
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **evalboard**: 3/8 — an unbounded tool call contributes to no bucket
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **lint**: 1/4 — is_core_path covers the whole core layer
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **lint**: 2/4 — declare CE044 and CE065 to ruff, and pin the id space
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **lint**: CE004 checks reports/ — stop borrowing CE066's exemption set
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **lint**: CE004 never fired on the relative import spelling
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **lint**: Let CE045 globs reach .claude/*.md surfaces
  ([#174](https://github.com/UiPath/coder_eval/pull/174),
  [`9af3db3`](https://github.com/UiPath/coder_eval/commit/9af3db3dfa04c82d49e4340eabfd220b47383639))

- **lint**: Resolve a relative import against the importing file
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **lint**: Stop the prose budget penalising usage examples
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **pricing**: Carry the exemption set into the generated mirror
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **timing**: 2/8 — a published window must match its own bounds
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 3/6 — a tool that closes between two windows is not model time
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 3/7 — a naive/aware mix names the pair that disagreed
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 5/6 — one clock basis per turn on antigravity and pi
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: A TurnClock for claude-code, and pi's two captured defects
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: Bracket the head and tail on the main thread only
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: Claude-code's windows tile across a tool result
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: Setup_ms marks from the task's start, not from _setup()
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: Stamp the turn bracket off the turn clock (CE064)
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: The bracket fixture's anchor cannot expire, and the tail is checked
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

### Chores

- Record two deferred harness candidates from the reports consolidation
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **timing**: Decompose_run's dead datetime import
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

### Documentation

- 2/7 — move timing and permissions rationale into .claude/notes
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- 3/7 — move agent-adapter rationale into .claude/notes
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- 4/4 — retarget prose that names deleted report modules
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- 4/7 — move orchestration rationale into .claude/notes
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- 5/5 — retarget every reports_* reference and record the rationale
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- 5/7 — move isolation, sandbox and CLI rationale into .claude/notes
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- 6/7 — move criteria, routing and judging rationale into .claude/notes
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- 7/7 — move reporting, harbor and telemetry rationale into .claude/notes
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- Move design rationale out of src/ into .claude/notes, and gate it
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- Record the four harness gaps the prose run did not close
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- Restore the self-containment clause on reports_html
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- Slim CLAUDE.md and split long-form rationale into .claude
  ([#174](https://github.com/UiPath/coder_eval/pull/174),
  [`9af3db3`](https://github.com/UiPath/coder_eval/commit/9af3db3dfa04c82d49e4340eabfd220b47383639))

- Slim CLAUDE.md, and drop a directory that never existed
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- Update CLAUDE.md with communication style and development command clarifications
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **harbor**: Apply the branch's prose rules to the bind-mount rewrite
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **harness**: 3/3 — message_id is what splits the timeline
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: 4/8 — say what each harness's clock basis actually is
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: 6/6 — the timing architecture as it now stands
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: Claude-code's generation windows are not tool-subtracted
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: Record three guards the head/tail review could not close
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: Register that the golden corpus cannot see a timing value move
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: Register the message_id gaps the final review surfaced
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: Register what the turn-timing run could not guard
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: Widen the measured head/tail figures to six turns per harness
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **notes**: Cut the duplicated catalogue and the unbuilt design
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **timing**: Every harness subtracts tool time now, not two
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

### Features

- **evalboard**: 3/4 — name the harness head and tail in the timeline strip
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harbor**: Bind-mount task.yaml/plugins/templates/extra_mounts instead of COPY, skip Dockerfile
  when unneeded, translate pre_run ([#175](https://github.com/UiPath/coder_eval/pull/175),
  [`7bf8966`](https://github.com/UiPath/coder_eval/commit/7bf896614edb58ef39492e3864847691c3c19dce))

- **lint**: 1/7 — prose budget ratchet and one home for rationale
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **lint**: CE067 — CLAUDE.md's tree must name every top-level package member
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **lint**: Replace the prose baseline with two self-adjusting rules
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **pricing**: 1/5 — generate the evalboard rate table from pricing.py
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **reports**: 6-7/7 — the offline report carries the buckets; a TS None-vs-0 guard
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **reports**: 7/8 — the buckets reach every surface through one function
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 1/6 — a two-sided residual gate for the four-bucket identity
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 1/7 — a committed, ms-exact magnitude sensor
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 4/4 — assert the buckets in replay, and record what they contain
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 4/7 — one meaning for harness_startup_ms, on all five
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: Book each turn's head and tail as their own buckets
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: Name the setup and grading phases; union a row's tool time
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

### Refactoring

- **opencode**: 8/8 — one duplicate parse ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **reports**: 2/5 — two DRY fixes and hoist 18 function-local imports
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **reports**: 3/5 — split reports_stats.py into stats, result_metrics and helpers
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **reports**: 4/5 — reports/ package, durations.py, and CE066
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **reports**: Generate the pricing mirror and split the reports layer
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **timing**: 2/6 — one close_window() for the tiling reducers
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 5/7 — one tool-subtraction, at the collector seam
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 5/8 — one home for the rules, and a stored tool union
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: 6/8 — the two sensors share one selection rule
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

### Testing

- **harness**: 2/7 — OpenCode and Pi get a corpus worth replaying
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: No test may read the pinned timing corpus
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: Pin why claude-code's zero head is left as a clamp
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **harness**: Stamp the two codex fixtures that timed themselves with now()
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **lint**: 2/3 — CE060, an AssistantMessage must declare its message_id
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **lint**: 2/4 — widen CE058 to the turn head/tail buckets
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **lint**: 4/6 — CE061, a window must come from the shared helper
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **lint**: CE058 form 6 — the zero its guard does not vouch for
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **lint**: Drop a personal path and de-duplicate the isolation pin
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **lint**: Drop two function-local json imports that shadow the module one
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **lint**: Guard the Rationale pointer's placement, not just its target
  ([#177](https://github.com/UiPath/coder_eval/pull/177),
  [`30f78f4`](https://github.com/UiPath/coder_eval/commit/30f78f4e15cee2da7e0e707f6b3390094256160d))

- **reports**: 3/4 — cover the HTML slowest-commands truncation branch
  ([#176](https://github.com/UiPath/coder_eval/pull/176),
  [`396c22c`](https://github.com/UiPath/coder_eval/commit/396c22ccaa7e4e77421acd8537483cf3adfa7d22))

- **timing**: 1/8 — the bracket's SOURCE, not just its presence
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))

- **timing**: Unify the fixture clocks and assert the four-bucket identity
  ([#165](https://github.com/UiPath/coder_eval/pull/165),
  [`6166b1e`](https://github.com/UiPath/coder_eval/commit/6166b1e714057c576fbbb1e4b2db6cb8dfd94cb9))


## v0.12.1 (2026-09-12)

### Bug Fixes

- Code review fixes for record-cli-review-fixes
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

- Resolve py/import-and-import-from CodeQL alerts in test_regrade.py +
  test_detached_grading_boundaries.py ([#161](https://github.com/UiPath/coder_eval/pull/161),
  [`6ab6b87`](https://github.com/UiPath/coder_eval/commit/6ab6b87b6112e5b9122bca86dc328b26f5c29188))

- **criteria**: 2/4 — a shim rule fault is an eval-config error, not an agent failure
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

- **evaluate**: Close the PR review findings on container-based detached grading
  ([#161](https://github.com/UiPath/coder_eval/pull/161),
  [`6ab6b87`](https://github.com/UiPath/coder_eval/commit/6ab6b87b6112e5b9122bca86dc328b26f5c29188))

- **evaluate**: Close the review blockers on container-based detached grading
  ([#161](https://github.com/UiPath/coder_eval/pull/161),
  [`6ab6b87`](https://github.com/UiPath/coder_eval/commit/6ab6b87b6112e5b9122bca86dc328b26f5c29188))

- **harbor**: Address code review findings from full 8-axis review
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **harbor**: Address PR review blockers (score-integrity, security, drops)
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **harbor**: Derive a prebuilt image's real WORKDIR instead of guessing /app
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **harbor**: Suppress pyright reportMissingImports for the harbor package
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **models**: Reference FlagPredicate at runtime so the cast is a real use
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

- **record_cli**: Close three real holes the Copilot review found
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

- **record_cli**: Reject an unusable response rule at load, and trace a shim fault
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

- **sandbox**: Give the sandbox venv system site packages
  ([#162](https://github.com/UiPath/coder_eval/pull/162),
  [`e7d8326`](https://github.com/UiPath/coder_eval/commit/e7d8326ddade4d63305f94238897b39db8af4317))

- **test**: Strip ANSI color before asserting --workspace-dir in CLI output
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **tests**: Harden harbor CLI-error assertions and Windows chmod checks
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **timing**: Account for generation and tool time on every harness
  ([#164](https://github.com/UiPath/coder_eval/pull/164),
  [`87102a3`](https://github.com/UiPath/coder_eval/commit/87102a357546672ae58c9c8474e609a4be3cb681))

### Build System

- **docker**: Bake the harbor extra into the coder-eval-agent image
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

### Continuous Integration

- **harbor**: Add Harbor E2E workflow (export + CoderEvalAgent round trip)
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

### Features

- **evaluate**: Grade a `driver: docker` row inside a container of its own image
  ([#161](https://github.com/UiPath/coder_eval/pull/161),
  [`6ab6b87`](https://github.com/UiPath/coder_eval/commit/6ab6b87b6112e5b9122bca86dc328b26f5c29188))

- **harbor**: Coder-eval as a Harbor agent (C1.2)
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **harbor**: Export coder-eval tasks to Harbor, with coder-eval as the grader
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **harbor**: Export experiment.yaml variants to Harbor task directories
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **harbor**: Fix agent workspace alignment, env passthrough, and template sources
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **harbor**: Task.yaml/experiment.yaml → Harbor export + coder-eval as a Harbor agent
  ([#166](https://github.com/UiPath/coder_eval/pull/166),
  [`9caffcb`](https://github.com/UiPath/coder_eval/commit/9caffcbbae1feeb498e40c83bf679289caab7148))

- **record_cli**: Serve a different canned response per invocation
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

### Refactoring

- **record_cli**: 1/4 — copy argv_match beside the shim instead of splicing it
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

### Testing

- Close three harness gaps this review surfaced
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

- **lint**: 4/4 — put the record_cli authoring surface under CE030 doc parity
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))

- **tasks**: 3/4 — add the record_cli per-invocation-response probe
  ([#150](https://github.com/UiPath/coder_eval/pull/150),
  [`3aca8e8`](https://github.com/UiPath/coder_eval/commit/3aca8e8010d6beb5147116d07e15118009e81991))


## v0.12.0 (2026-09-09)

### Bug Fixes

- Code review fixes for pi-harness ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **container**: Arm the heartbeat watchdog only inside the container
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **criteria**: Refuse an out-of-sandbox criterion path instead of scoring it 0.0
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **eval**: Address the medium and low findings from the branch review
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **eval**: Close the verdict-correctness gaps in detached grading
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **evalboard**: Show per-row cost for open-weight harnesses (Pi)
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **execute**: Close the verdict-changing and trust-boundary defects in detached grading
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **execute**: Close the verdict-divergence, trust-gate and fabricated-rate defects
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **execute**: Move post_run to the grading phase and stop the record lying about its driver
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **pi**: Address bai-uipath review — apportionment caveat + token/telemetry minors
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Do not forward allowed_tools/disallowed_tools to Pi
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Multi-model review — gate error-crash on intentional cuts + dead dup + doc/guard nits
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Review blockers — session-id sanitize, error crash, telemetry warn, tool map, CE047
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **security**: Close the three CodeQL findings on the detached-grading diff
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **tasks**: Make the two remaining absolute criterion paths reachable, and add CE055
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **tests**: Kill the CodeQL taint source and the Windows mode assertion
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

### Documentation

- **agents**: 4/4 — add Pi harness docs + enumeration-surface parity
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **docker**: Fix env_passthrough model name + list Pi in baked-toolchain docs
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: 3/4 — document docker support for Pi
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Correct plugins->--skill support + OPENROUTER passthrough claims
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Fix tool-enforcement claims + cost docstring after review
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

### Features

- **agents**: 2/4 — add PiAgent harness (pi --mode json) + registration
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **cli**: `coder-eval execute` + detached grading via `evaluate <run_dir>`
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **cli**: Add `coder-eval execute` — run tasks without grading them
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **cli**: Grade an executed run afterwards — `evaluate <run_dir>` + `Sandbox.adopt`
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **cli**: Make --resume distinguish "executed" from "graded"
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **docker**: 1/4 — bake the pinned Pi CLI into docker/Dockerfile
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **evalboard**: Show the Pi logo + "Pi" in the harness view
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **models**: 1/4 — add AgentKind.PI + PiAgentConfig model
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Add Pi harness (`--type pi`) with docker + skill injection
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Load agent.plugins skills via --skill + harden turn/token handling
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **sandbox**: 2/4 — forward OPENROUTER_API_KEY into docker containers
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **tasks**: 3/4 — add local pi_smoke_test task
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

### Refactoring

- **agents**: Hoist shared plugins->skills resolver into agents/_skills.py
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

### Testing

- Fix two CI-only failures in the detached-grading tests
  ([#154](https://github.com/UiPath/coder_eval/pull/154),
  [`0fe8cb0`](https://github.com/UiPath/coder_eval/commit/0fe8cb01e6e49dbe1c5e3905ac62fd7fce2851da))

- **docker**: 4/4 — guard that the Dockerfile bakes a pinned Pi CLI
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Assign the awaited cancel result to silence CodeQL 'no effect'
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Install shutil.which patch so the env-info test doesn't need the real CLI
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Port OpenCode teardown + cost-fallback matrices (blockers 3, 4)
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))

- **pi**: Scrub personal scratchpad path from happy-stream fixture
  ([#159](https://github.com/UiPath/coder_eval/pull/159),
  [`57c9e33`](https://github.com/UiPath/coder_eval/commit/57c9e33620e222d9e238983cd9057d2e852015be))


## v0.11.7 (2026-09-08)

### Bug Fixes

- **deps**: Bump google-antigravity 0.1.7 -> 0.1.8 (Defender FP on the harness)
  ([#158](https://github.com/UiPath/coder_eval/pull/158),
  [`48a4d53`](https://github.com/UiPath/coder_eval/commit/48a4d5375f5cf0ce12f956ba77cbe4d48e4be543))

- **deps**: Bump google-antigravity to 0.1.8 to clear a Defender false positive on the bundled
  harness [PILOT-7463] ([#158](https://github.com/UiPath/coder_eval/pull/158),
  [`48a4d53`](https://github.com/UiPath/coder_eval/commit/48a4d5375f5cf0ce12f956ba77cbe4d48e4be543))

- **docs**: Update Antigravity version in docs
  ([#158](https://github.com/UiPath/coder_eval/pull/158),
  [`48a4d53`](https://github.com/UiPath/coder_eval/commit/48a4d5375f5cf0ce12f956ba77cbe4d48e4be543))

- **evalboard**: Always show every known harness in the filter
  ([#152](https://github.com/UiPath/coder_eval/pull/152),
  [`5e7d2b6`](https://github.com/UiPath/coder_eval/commit/5e7d2b6e69de43fbfc0c961e43c8b540da5b403f))

- **evalboard**: Stop counting one model as two in the run header
  ([#152](https://github.com/UiPath/coder_eval/pull/152),
  [`5e7d2b6`](https://github.com/UiPath/coder_eval/commit/5e7d2b6e69de43fbfc0c961e43c8b540da5b403f))

- **pricing**: Refresh the rate card and add gemini 3.7/3.8 Flash
  ([#155](https://github.com/UiPath/coder_eval/pull/155),
  [`be98f9d`](https://github.com/UiPath/coder_eval/commit/be98f9d4bd02e12482f16cec3a57ab5c54be8149))

### Documentation

- Add intro video and make the README agent-agnostic
  ([#157](https://github.com/UiPath/coder_eval/pull/157),
  [`d715f85`](https://github.com/UiPath/coder_eval/commit/d715f856e32289be068dda7049251486660496ec))

- Widen the framing past skills-only and guard the agent roster with CE047
  ([#157](https://github.com/UiPath/coder_eval/pull/157),
  [`d715f85`](https://github.com/UiPath/coder_eval/commit/d715f856e32289be068dda7049251486660496ec))

- **deps**: Drop the Defender rationale from the antigravity pin comment
  ([#158](https://github.com/UiPath/coder_eval/pull/158),
  [`48a4d53`](https://github.com/UiPath/coder_eval/commit/48a4d5375f5cf0ce12f956ba77cbe4d48e4be543))

- **evalboard**: Trim the comments added by this branch
  ([#152](https://github.com/UiPath/coder_eval/pull/152),
  [`5e7d2b6`](https://github.com/UiPath/coder_eval/commit/5e7d2b6e69de43fbfc0c961e43c8b540da5b403f))

- **pricing**: Trim the rate-card comments to what affects an edit
  ([#155](https://github.com/UiPath/coder_eval/pull/155),
  [`be98f9d`](https://github.com/UiPath/coder_eval/commit/be98f9d4bd02e12482f16cec3a57ab5c54be8149))

- **readme**: Add intro video and make the README agent-agnostic
  ([#157](https://github.com/UiPath/coder_eval/pull/157),
  [`d715f85`](https://github.com/UiPath/coder_eval/commit/d715f856e32289be068dda7049251486660496ec))

- **readme**: Play the intro video inline, with YouTube as the fallback
  ([#157](https://github.com/UiPath/coder_eval/pull/157),
  [`d715f85`](https://github.com/UiPath/coder_eval/commit/d715f856e32289be068dda7049251486660496ec))

- **readme**: Tell viewers to unmute the inline video
  ([#157](https://github.com/UiPath/coder_eval/pull/157),
  [`d715f85`](https://github.com/UiPath/coder_eval/commit/d715f856e32289be068dda7049251486660496ec))

- **stub**: Make the Pages stub and package metadata agent-agnostic
  ([#157](https://github.com/UiPath/coder_eval/pull/157),
  [`d715f85`](https://github.com/UiPath/coder_eval/commit/d715f856e32289be068dda7049251486660496ec))

- **tutorial**: Stop sending first-timers through the contributor toolchain
  ([#157](https://github.com/UiPath/coder_eval/pull/157),
  [`d715f85`](https://github.com/UiPath/coder_eval/commit/d715f856e32289be068dda7049251486660496ec))

### Features

- **evalboard**: Add loading skeletons to the slow routes
  ([#152](https://github.com/UiPath/coder_eval/pull/152),
  [`5e7d2b6`](https://github.com/UiPath/coder_eval/commit/5e7d2b6e69de43fbfc0c961e43c8b540da5b403f))

### Performance Improvements

- **evalboard**: Cut page load time and show loading state while pages load
  ([#152](https://github.com/UiPath/coder_eval/pull/152),
  [`5e7d2b6`](https://github.com/UiPath/coder_eval/commit/5e7d2b6e69de43fbfc0c961e43c8b540da5b403f))

- **evalboard**: Move repeated per-row utility classes into the stylesheet
  ([#152](https://github.com/UiPath/coder_eval/pull/152),
  [`5e7d2b6`](https://github.com/UiPath/coder_eval/commit/5e7d2b6e69de43fbfc0c961e43c8b540da5b403f))

- **evalboard**: Stop re-reading the whole run store on every render
  ([#152](https://github.com/UiPath/coder_eval/pull/152),
  [`5e7d2b6`](https://github.com/UiPath/coder_eval/commit/5e7d2b6e69de43fbfc0c961e43c8b540da5b403f))


## v0.11.6 (2026-09-01)

### Bug Fixes

- **action**: Drop the literal expression syntax from a run-step comment
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **action**: Stop the env passthrough mutating the action's own shell
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **docs**: Drop the last references to inputs that no longer exist
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **evalboard**: Even out the variant tiles and keep a task's arms adjacent
  ([#145](https://github.com/UiPath/coder_eval/pull/145),
  [`6780227`](https://github.com/UiPath/coder_eval/commit/6780227e5e431b4c1099f2f88839be37540dcd71))

- **evalboard**: Resolve a variant-less task link to the task's first arm
  ([#145](https://github.com/UiPath/coder_eval/pull/145),
  [`6780227`](https://github.com/UiPath/coder_eval/commit/6780227e5e431b4c1099f2f88839be37540dcd71))

### Documentation

- **action**: Trim the comment bulk on the eight-input surface
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **evalboard**: Trim variant commentary and redundant tests
  ([#145](https://github.com/UiPath/coder_eval/pull/145),
  [`6780227`](https://github.com/UiPath/coder_eval/commit/6780227e5e431b4c1099f2f88839be37540dcd71))

### Features

- **action**: Add working-directory, extras, extra-packages, prerelease and args inputs
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **action**: Refactor github action input surface around args; harden env passthrough
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **evalboard**: Register an unlisted gha source for ad-hoc dispatch runs
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **evalboard**: Render multi-variant runs, one row per (task, arm)
  ([#145](https://github.com/UiPath/coder_eval/pull/145),
  [`6780227`](https://github.com/UiPath/coder_eval/commit/6780227e5e431b4c1099f2f88839be37540dcd71))

### Refactoring

- **action**: Drop every forwarding input; flags go through args
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **evalboard**: Drop the variant colour palette and the spread helper
  ([#145](https://github.com/UiPath/coder_eval/pull/145),
  [`6780227`](https://github.com/UiPath/coder_eval/commit/6780227e5e431b4c1099f2f88839be37540dcd71))

- **evalboard**: Report pass rate per arm instead of alongside a blended one
  ([#145](https://github.com/UiPath/coder_eval/pull/145),
  [`6780227`](https://github.com/UiPath/coder_eval/commit/6780227e5e431b4c1099f2f88839be37540dcd71))

### Testing

- Drop the skip-guard unit test ([#146](https://github.com/UiPath/coder_eval/pull/146),
  [`d679ff2`](https://github.com/UiPath/coder_eval/commit/d679ff2667f2c1e76a5d6384059107be4538c750))

- Skip the enforcement live tests when the agent declines to try
  ([#146](https://github.com/UiPath/coder_eval/pull/146),
  [`d679ff2`](https://github.com/UiPath/coder_eval/commit/d679ff2667f2c1e76a5d6384059107be4538c750))

- **action**: Record stub argv from bash so Windows argv is byte-exact
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))

- **action**: Stop Git Bash rewriting the absolute path in the install-spec tests
  ([#147](https://github.com/UiPath/coder_eval/pull/147),
  [`7b81456`](https://github.com/UiPath/coder_eval/commit/7b81456e4f4ef8d26eaa9fdf8afe499376164d6b))


## v0.11.5 (2026-08-28)

### Bug Fixes

- **opencode**: Bound the post-EOF reap, reap the whole process group, test every failure path
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Close the remaining review findings on the harness
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Gate on captured tokens, canonicalize tool args, pin max_turns
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Inject plugin skills so skill suites measure the skills
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Keep the smoke task out of the CI smoke-pass bucket
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Map apply_patch to Write so GPT-family edits are seen by criteria
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Reap the CLI on every turn exit, test the sandbox env contract
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Spread super() in get_environment_info; guard with CE046
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Typecheck on Windows, satisfy both CodeQL findings
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **plugin**: Close the review's verified gaps — regex blind spot, parallel surfaces, runtime guard
  ([#143](https://github.com/UiPath/coder_eval/pull/143),
  [`c565ebb`](https://github.com/UiPath/coder_eval/commit/c565ebb8c8c7d895489d2ae6e244959ba12470af))

- **plugin**: Correct the skill-reachability path — every generated activation suite reports recall
  0.0 ([#143](https://github.com/UiPath/coder_eval/pull/143),
  [`c565ebb`](https://github.com/UiPath/coder_eval/commit/c565ebb8c8c7d895489d2ae6e244959ba12470af))

- **plugin**: Correct the skill-reachability path, and reuse PR #109's measured descriptions
  ([#143](https://github.com/UiPath/coder_eval/pull/143),
  [`c565ebb`](https://github.com/UiPath/coder_eval/commit/c565ebb8c8c7d895489d2ae6e244959ba12470af))

- **routing**: Decouple simulator route from checker_context.api_route
  ([#144](https://github.com/UiPath/coder_eval/pull/144),
  [`88ff0f0`](https://github.com/UiPath/coder_eval/commit/88ff0f0ff910f4c3d9c6b81c5b2b88356240a3c4))

- **routing**: Reinstate litellm+agent_judge rejection guard
  ([#144](https://github.com/UiPath/coder_eval/pull/144),
  [`88ff0f0`](https://github.com/UiPath/coder_eval/commit/88ff0f0ff910f4c3d9c6b81c5b2b88356240a3c4))

- **routing**: Restore LiteLLM->Claude pin on simulator_route
  ([#144](https://github.com/UiPath/coder_eval/pull/144),
  [`88ff0f0`](https://github.com/UiPath/coder_eval/commit/88ff0f0ff910f4c3d9c6b81c5b2b88356240a3c4))

- **test**: Add CE045, document the plugin-path divergence, unpin a test from ordering
  ([#143](https://github.com/UiPath/coder_eval/pull/143),
  [`c565ebb`](https://github.com/UiPath/coder_eval/commit/c565ebb8c8c7d895489d2ae6e244959ba12470af))

- **utils**: Use explicit concatenation in the plugin-root warning
  ([#143](https://github.com/UiPath/coder_eval/pull/143),
  [`c565ebb`](https://github.com/UiPath/coder_eval/commit/c565ebb8c8c7d895489d2ae6e244959ba12470af))

### Chores

- **opencode**: Standardize on deepseek-v4-pro, drop the flash-0731 rate entry
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **plugin**: Answer "skills only?", fold tags into keywords, add CE044
  ([#141](https://github.com/UiPath/coder_eval/pull/141),
  [`2ae9b7b`](https://github.com/UiPath/coder_eval/commit/2ae9b7badb10831a11d81e703aa5e7a981616ace))

- **plugin**: Give both author objects the same contact address
  ([#141](https://github.com/UiPath/coder_eval/pull/141),
  [`2ae9b7b`](https://github.com/UiPath/coder_eval/commit/2ae9b7badb10831a11d81e703aa5e7a981616ace))

- **plugin**: Give the marketplace owner a contact address
  ([#141](https://github.com/UiPath/coder_eval/pull/141),
  [`2ae9b7b`](https://github.com/UiPath/coder_eval/commit/2ae9b7badb10831a11d81e703aa5e7a981616ace))

- **plugin**: Lead both manifests with skill evaluation, add discovery metadata
  ([#141](https://github.com/UiPath/coder_eval/pull/141),
  [`2ae9b7b`](https://github.com/UiPath/coder_eval/commit/2ae9b7badb10831a11d81e703aa5e7a981616ace))

- **plugin**: Pin both manifests to their published JSON schemas
  ([#141](https://github.com/UiPath/coder_eval/pull/141),
  [`2ae9b7b`](https://github.com/UiPath/coder_eval/commit/2ae9b7badb10831a11d81e703aa5e7a981616ace))

### Documentation

- **opencode**: Note _TERM_GRACE_SECONDS's second role as the post-EOF exit grace
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

### Features

- **agents**: Add OpenCode harness with opt-in [opencode] extra
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))

- **opencode**: Add require_token_telemetry, an escape hatch for the zero-token guard
  ([#115](https://github.com/UiPath/coder_eval/pull/115),
  [`5532b87`](https://github.com/UiPath/coder_eval/commit/5532b87ac218f6e413479ad7e2eb8d11d89686b9))


## v0.11.4 (2026-08-27)

### Chores

- Add @CarlesUIPath as a code owner ([#140](https://github.com/UiPath/coder_eval/pull/140),
  [`8fff865`](https://github.com/UiPath/coder_eval/commit/8fff8651589b2e43922321c689a66bb3aa41330d))

- Sync PR-review comment allowlist with CODEOWNERS
  ([#140](https://github.com/UiPath/coder_eval/pull/140),
  [`8fff865`](https://github.com/UiPath/coder_eval/commit/8fff8651589b2e43922321c689a66bb3aa41330d))

### Features

- **docker**: Bake litellm extra into the docker image
  ([#142](https://github.com/UiPath/coder_eval/pull/142),
  [`3f4ae36`](https://github.com/UiPath/coder_eval/commit/3f4ae363b15024e2a033cf92ccda6befaef3a8b9))


## v0.11.3 (2026-08-27)

### Bug Fixes

- **checker-context**: Typed model, reject litellm+agent_judge/sim, live test
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

- **eval-routing**: Restore DEFAULT_JUDGE_MODEL floor + add litellm judge transport
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

- **evalboard**: Exclude carried-forward passes from the wall-clock aggregates
  ([#125](https://github.com/UiPath/coder_eval/pull/125),
  [`dd918e6`](https://github.com/UiPath/coder_eval/commit/dd918e68a454f39c8254f74fe2e4f346cff3a16f))

- **release**: Pin python-semantic-release + GitPython to unbreak version bump
  ([#139](https://github.com/UiPath/coder_eval/pull/139),
  [`ef74014`](https://github.com/UiPath/coder_eval/commit/ef74014d3dd4b389f794e0cba743fc67ed430df8))

- **routing**: Make _resolve_backend_route's match exhaustive
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

### Continuous Integration

- Retrigger checks (GH Actions appeared stalled repo-wide)
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

- Retrigger checks (previous push did not trigger CI)
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

- **fix**: Install litellm extra for pyright, address CodeQL findings
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

### Documentation

- **timing**: Trim justification prose from the wall-clock comments
  ([#125](https://github.com/UiPath/coder_eval/pull/125),
  [`dd918e6`](https://github.com/UiPath/coder_eval/commit/dd918e68a454f39c8254f74fe2e4f346cff3a16f))

### Features

- **eval-routing**: Decouple judge/agent_judge backend+model from the agent's own route
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

- **eval-routing**: Decouple judge/agent_judge backend+model from the agent's route
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

- **evalboard**: Chart seconds per passed task on the overview
  ([#125](https://github.com/UiPath/coder_eval/pull/125),
  [`dd918e6`](https://github.com/UiPath/coder_eval/commit/dd918e68a454f39c8254f74fe2e4f346cff3a16f))

- **evalboard**: Read the time ratio without hovering
  ([#125](https://github.com/UiPath/coder_eval/pull/125),
  [`dd918e6`](https://github.com/UiPath/coder_eval/commit/dd918e68a454f39c8254f74fe2e4f346cff3a16f))

- **evalboard**: Replace the turn-budget signal with time per passed task
  ([#125](https://github.com/UiPath/coder_eval/pull/125),
  [`dd918e6`](https://github.com/UiPath/coder_eval/commit/dd918e68a454f39c8254f74fe2e4f346cff3a16f))

- **evalboard**: Run the wall-clock signal beside the turn budget, behind tabs
  ([#125](https://github.com/UiPath/coder_eval/pull/125),
  [`dd918e6`](https://github.com/UiPath/coder_eval/commit/dd918e68a454f39c8254f74fe2e4f346cff3a16f))

- **litellm-judge**: Support arbitrary litellm kwargs via params/auth
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))

### Refactoring

- **litellm-judge**: Drop settings coupling, rename auth to env_params
  ([#137](https://github.com/UiPath/coder_eval/pull/137),
  [`727bb7b`](https://github.com/UiPath/coder_eval/commit/727bb7bee459b43c51af93067907687c5e04cfc8))


## v0.11.2 (2026-08-24)

### Bug Fixes

- **docker**: Expand ~ and $VAR in extra_mounts destinations
  ([#128](https://github.com/UiPath/coder_eval/pull/128),
  [`02dbf69`](https://github.com/UiPath/coder_eval/commit/02dbf694705fd3f7de4ce164230a70945f08a1ce))

- **docker**: Reject expansions that inject a ':' into a mount path
  ([#128](https://github.com/UiPath/coder_eval/pull/128),
  [`02dbf69`](https://github.com/UiPath/coder_eval/commit/02dbf694705fd3f7de4ce164230a70945f08a1ce))

### Documentation

- **docker**: Trim the extra_mounts destination comments to scope
  ([#128](https://github.com/UiPath/coder_eval/pull/128),
  [`02dbf69`](https://github.com/UiPath/coder_eval/commit/02dbf694705fd3f7de4ce164230a70945f08a1ce))


## v0.11.1 (2026-08-21)

### Bug Fixes

- **ci**: Pin pip floor to 26.2 to close PYSEC-2026-3721
  ([#133](https://github.com/UiPath/coder_eval/pull/133),
  [`beecedd`](https://github.com/UiPath/coder_eval/commit/beeceddc521957d3cb53f944b7877dada1155548))

- **codex**: Store command output whole in result_summary (+ code-review fixes)
  ([#127](https://github.com/UiPath/coder_eval/pull/127),
  [`3d09f0f`](https://github.com/UiPath/coder_eval/commit/3d09f0f4d966f619405058aca44aa982b1ba265a))

- **deps**: Address PR #133 review — anthropic 1.0.0 dropped temperature kwarg
  ([#133](https://github.com/UiPath/coder_eval/pull/133),
  [`beecedd`](https://github.com/UiPath/coder_eval/commit/beeceddc521957d3cb53f944b7877dada1155548))

- **deps**: Bump anthropic to 1.0.0 and migrate Bedrock judge path to httpx2
  ([#133](https://github.com/UiPath/coder_eval/pull/133),
  [`beecedd`](https://github.com/UiPath/coder_eval/commit/beeceddc521957d3cb53f944b7877dada1155548))

- **deps**: Bump anthropic to 1.0.0, migrate Bedrock judge path to httpx2
  ([#133](https://github.com/UiPath/coder_eval/pull/133),
  [`beecedd`](https://github.com/UiPath/coder_eval/commit/beeceddc521957d3cb53f944b7877dada1155548))

- **deps**: Re-lock pip to 26.2.1 to actually close PYSEC-2026-3721
  ([#133](https://github.com/UiPath/coder_eval/pull/133),
  [`beecedd`](https://github.com/UiPath/coder_eval/commit/beeceddc521957d3cb53f944b7877dada1155548))


## v0.11.0 (2026-08-19)

### Bug Fixes

- **docker**: Restore container access after the DAC cap drop, shield the task dir
  ([#106](https://github.com/UiPath/coder_eval/pull/106),
  [`56bffad`](https://github.com/UiPath/coder_eval/commit/56bffad6acc4c0b32357bd25334bedd403c2f0d0))

- **reference**: Address code review and CodeQL findings
  ([#106](https://github.com/UiPath/coder_eval/pull/106),
  [`56bffad`](https://github.com/UiPath/coder_eval/commit/56bffad6acc4c0b32357bd25334bedd403c2f0d0))

- **reference**: Address PR review — scoring correctness, fail-closed anti-cheat
  ([#106](https://github.com/UiPath/coder_eval/pull/106),
  [`56bffad`](https://github.com/UiPath/coder_eval/commit/56bffad6acc4c0b32357bd25334bedd403c2f0d0))

- **reference**: Clear remaining CodeQL alerts
  ([#106](https://github.com/UiPath/coder_eval/pull/106),
  [`56bffad`](https://github.com/UiPath/coder_eval/commit/56bffad6acc4c0b32357bd25334bedd403c2f0d0))

### Documentation

- **reference**: Record why READ_ONLY_MODE exists, and what is left to wire
  ([#106](https://github.com/UiPath/coder_eval/pull/106),
  [`56bffad`](https://github.com/UiPath/coder_eval/commit/56bffad6acc4c0b32357bd25334bedd403c2f0d0))

### Features

- **reference**: Directory-only references + anti-cheat permission window
  ([#106](https://github.com/UiPath/coder_eval/pull/106),
  [`56bffad`](https://github.com/UiPath/coder_eval/commit/56bffad6acc4c0b32357bd25334bedd403c2f0d0))

### Testing

- **early-stop**: CE036 enforces the live_verdict determinism + monotonicity contract
  ([#126](https://github.com/UiPath/coder_eval/pull/126),
  [`d854004`](https://github.com/UiPath/coder_eval/commit/d854004a5ec4fce0dab16d17d809a93c448fa022))

- **reference**: Skip host-side chmod assertions on Windows
  ([#106](https://github.com/UiPath/coder_eval/pull/106),
  [`56bffad`](https://github.com/UiPath/coder_eval/commit/56bffad6acc4c0b32357bd25334bedd403c2f0d0))


## v0.10.2 (2026-08-18)

### Continuous Integration

- Exclude attestation sidecars from the PyPI artifact-identity assert
  ([#124](https://github.com/UiPath/coder_eval/pull/124),
  [`7d8a771`](https://github.com/UiPath/coder_eval/commit/7d8a771f51fc8694a90f55477d410a55235a4d8a))


## v0.10.1 (2026-08-18)

### Continuous Integration

- Bump gh-action-pypi-publish to v1.14.2 to accept Metadata-Version 2.5
  ([#123](https://github.com/UiPath/coder_eval/pull/123),
  [`a65ee69`](https://github.com/UiPath/coder_eval/commit/a65ee69a65f97bb3e7e2fbff942c2a110b3c07ee))


## v0.10.0 (2026-08-18)

### Bug Fixes

- Code review fixes for the Claude Code plugin marketplace
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Code review fixes for the plugin generic-adopter plan
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Code review fixes for the plugin-audit P0/P1 plan
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Derive the poll loop's exit bound from the turn's actual timeout
  ([#111](https://github.com/UiPath/coder_eval/pull/111),
  [`d3f1432`](https://github.com/UiPath/coder_eval/commit/d3f14327b7d5ee0664b457fc0712ea8a1ad2c1ab))

- Make lint-tasks' read-only rule outlive the frontmatter deny
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Reconcile the plugin branch with main after rebase
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Remove redundant asyncio re-import flagged by CodeQL
  ([#111](https://github.com/UiPath/coder_eval/pull/111),
  [`d3f1432`](https://github.com/UiPath/coder_eval/commit/d3f14327b7d5ee0664b457fc0712ea8a1ad2c1ab))

- **agent**: Address PR review — simulator replace mode, preset-aware reports, replace validator
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **agent**: Address PR review — unconditional preset, judge replace seam
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **agent**: Align Codex system_prompt with the append-only contract
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **agent**: Append system_prompt to the Claude Code preset instead of replacing
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **agent**: Reject a blank system_prompt_file under replace mode
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **agent**: Resolve system_prompt_file atomically and reject blank prompts
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **antigravity**: Poll for backgrounded work instead of grading it incomplete
  ([#111](https://github.com/UiPath/coder_eval/pull/111),
  [`d3f1432`](https://github.com/UiPath/coder_eval/commit/d3f14327b7d5ee0664b457fc0712ea8a1ad2c1ab))

- **ci**: Address PR #81 review — undefined step output, dead job gate, CE035
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

- **ci**: Close the five gate-correctness findings from the code review
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

- **ci**: Code review fixes for the published-action verification
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

- **ci**: Fail the published-action gate on a run-limit breach
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

- **ci**: Harden promote ordering and stop preflight misdiagnosing healthy lag
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

- **claude**: Make Claude speak English, not Claudish
  ([#118](https://github.com/UiPath/coder_eval/pull/118),
  [`5006c91`](https://github.com/UiPath/coder_eval/commit/5006c914347d6bdbc94f6f7c70384903028ffd50))

- **cli-called**: Move alternation to verb_any_of, close review findings
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **codex**: Fold sub-agent tokens on a turn-cap stop
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **codex**: Report per-turn tokens instead of the thread-cumulative total
  ([#113](https://github.com/UiPath/coder_eval/pull/113),
  [`80f3523`](https://github.com/UiPath/coder_eval/commit/80f352316813676d8fffb3b9d8cb30d7fcd7f9c2))

- **deps**: Bump sqlparse 0.5.5 -> 0.6.0 to clear the pip-audit gate
  ([#120](https://github.com/UiPath/coder_eval/pull/120),
  [`ea5a3fc`](https://github.com/UiPath/coder_eval/commit/ea5a3fc89c3448bfab723b573ea18e11db4184ec))

- **deps**: Bump sqlparse to 0.6.0 and close pre/post-run subprocess transports
  ([#120](https://github.com/UiPath/coder_eval/pull/120),
  [`ea5a3fc`](https://github.com/UiPath/coder_eval/commit/ea5a3fc89c3448bfab723b573ea18e11db4184ec))

- **evalboard**: Address review findings on the Scribe source layer
  ([#116](https://github.com/UiPath/coder_eval/pull/116),
  [`d6f8d7b`](https://github.com/UiPath/coder_eval/commit/d6f8d7bd44c3a48109e745fecbe2ac5c7ce2451d))

- **evaluation**: Harden post-failure evidence
  ([#119](https://github.com/UiPath/coder_eval/pull/119),
  [`636e87d`](https://github.com/UiPath/coder_eval/commit/636e87d5cbf28fe1ade30876a7251cbb7b24d950))

- **orchestrator**: Close pre/post-run subprocess transports so Windows CI stops leaking
  ([#120](https://github.com/UiPath/coder_eval/pull/120),
  [`ea5a3fc`](https://github.com/UiPath/coder_eval/commit/ea5a3fc89c3448bfab723b573ea18e11db4184ec))

- **plugin**: Address PR #82 review — reachable activation suites, least-privilege CI
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: Address the three PR #82 findings left open
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: Make analyze compute its numbers, and weight smoke criteria honestly
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: Name the tautological-criterion trap in init and task
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: Wire the skill source into the ci skill's scheduled drift run
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **tasks**: Armed positives must require success, guarded by CE034
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **test**: Resolve bash by absolute path so Windows CI stops hitting WSL
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

### Chores

- Reconcile the published-action verification with main
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

- Renumber a rebase-collided lint-rule candidate
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

- **agents**: Drop config_support and the Antigravity tool mapping
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **agents**: Drop the system_prompt changes from this PR
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **plugin**: Pin plugin.json to 0.9.6 after rebasing onto the release
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: Regenerate the bundled criteria reference
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

### Code Style

- Sort claude_agent_sdk.types import ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

### Continuous Integration

- **release**: Promote v0 only after PyPI publish, verify the published action
  ([#81](https://github.com/UiPath/coder_eval/pull/81),
  [`9cc45da`](https://github.com/UiPath/coder_eval/commit/9cc45daf04c86bb0d0e50779927b72878554bb76))

### Documentation

- Add Tutorial 07 for the plugin, and fix two gaps in PLUGIN.md
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Defer one harness candidate from the plugin-audit run
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Rework Tutorial 07 after review — accuracy fixes and far less narration
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Stop teaching the recursive task glob the ci skill forbids
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- Use current-generation models in examples ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **claude**: Drop the config_support contract from the repo guide
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **cli-called**: Drop the hardcoded subcommand count
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **cli-called**: Fix the guide's orphaned exact_positional prerequisites
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **cli-called**: Fix two unclear field descriptions
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **cli-called**: Name the bug the detail renderer's source avoids
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **cli-called**: Put the offset comment's two reasons on their own lines
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **cli-called**: Trim comments to the whys ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **parity**: State the real final_status of a capped run
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **run-limits**: Keep the contract on the page, the measurements in the PR
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **run-limits**: Re-measure the antigravity timeout case after the poll loop
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **run-limits**: Record the measured cross-harness parity results
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

### Features

- **agent**: Emit system_prompt_semantics from the Agent base
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **agent**: Record system_prompt_semantics marker in environment_info
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **agents**: Honor run_limits.max_turns on codex and antigravity
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **agents**: Make a base-config field mean the same thing on every harness
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **cli-called**: Accept a list of verb spellings
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **cli-called**: Accept alternative verbs via verb_any_of
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **cli-called**: Add exact_positional to pin the argument tail
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **evalboard**: Add a Scribe tab, reading the Autopilot suite's own blob container
  ([#116](https://github.com/UiPath/coder_eval/pull/116),
  [`d6f8d7b`](https://github.com/UiPath/coder_eval/commit/d6f8d7bd44c3a48109e745fecbe2ac5c7ce2451d))

- **evaluation**: Preserve criteria after agent failures
  ([#119](https://github.com/UiPath/coder_eval/pull/119),
  [`636e87d`](https://github.com/UiPath/coder_eval/commit/636e87d5cbf28fe1ade30876a7251cbb7b24d950))

- **lint**: CE026 clause 4 — snippet `with:` keys must be real action inputs
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 1/5 — the bundled criteria reference explains optional fields
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 1/6 — discover the eval tree instead of assuming tasks/ and runs/latest
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 1/6 — marketplace + coder-eval plugin skeleton
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 2/5 — shared adversarial task rubric, applied by `task`
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 2/6 — analyze reads the run's actual schema, not one generation's
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 2/6 — generate the bundled criteria reference, guard it with CE032
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 3/5 — a real run becomes part of done in `task`
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 3/6 — resolve the version a project pins before validating anything
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 3/6 — skill-check skill and the canonical activation suite
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 4/5 — `/coder-eval:lint-tasks`, a read-only reviewer of existing tasks
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 4/6 — init and task skills ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 4/6 — look before you write: skill-check, init, lint-tasks
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 5/5 — activation budgets in `skill-check`, layer routing in `analyze`
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 5/6 — analyze and ci skills ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 5/6 — repo convention wins, and the CI gate stops measuring the wrong set
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 6/6 — document the criterion aliases the loader accepts, from the models
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: 6/6 — validate the plugin in CI, extend CE026, document it
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: CLI-driving skills offer to install coder-eval, asking first
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **plugin**: Ship coder_eval as a Claude Code plugin + marketplace
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

### Refactoring

- Retire the repo-local twins of the plugin's authoring skills
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **agent**: Resolve the system prompt to a value, not a mode string
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

- **cli-called**: Collapse the pairwise verb check to itertools.combinations
  ([#103](https://github.com/UiPath/coder_eval/pull/103),
  [`f7e9fda`](https://github.com/UiPath/coder_eval/commit/f7e9fda4d09d97654821bee24c61ecd76838277a))

- **plugin**: Rename skill-check to check-skill, and write the naming rule down
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **reports**: Read the recorded prompt regime instead of sniffing its shape
  ([#92](https://github.com/UiPath/coder_eval/pull/92),
  [`fddd3c5`](https://github.com/UiPath/coder_eval/commit/fddd3c55ffa2074061caf1ba5128005df0c5a3b0))

### Testing

- Defer the plugin-skill repo-file containment guard
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **antigravity**: Clear the CodeQL findings on the fake SDK helper
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **antigravity**: Pin the SDK half of the env seam contract
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **plugin**: Make a new skill declare whether it needs eval-root discovery
  ([#82](https://github.com/UiPath/coder_eval/pull/82),
  [`02e5151`](https://github.com/UiPath/coder_eval/commit/02e515106e2a59acc1640642957a28f3f737b436))

- **run-limits**: Add cross-harness max_turns / turn_timeout fixtures
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **run-limits**: Make the max_turns fixture assert the cap bound
  ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))

- **run-limits**: Tag the parity fixtures ([#110](https://github.com/UiPath/coder_eval/pull/110),
  [`12c5031`](https://github.com/UiPath/coder_eval/commit/12c5031078c64b363f01a1a92803cf3fa06ac400))


## v0.9.6 (2026-08-11)

### Bug Fixes

- Code review fixes for evalboard path-to-ga stale tags and mature passes
  ([#94](https://github.com/UiPath/coder_eval/pull/94),
  [`ce006c1`](https://github.com/UiPath/coder_eval/commit/ce006c19b594701e90aec1d63cae15b337c0e06d))

- Review round 2 — gate evalboard in CI, correct GPT-5.6 rates
  ([#94](https://github.com/UiPath/coder_eval/pull/94),
  [`ce006c1`](https://github.com/UiPath/coder_eval/commit/ce006c19b594701e90aec1d63cae15b337c0e06d))

- **ci**: Correct defects in the uipath runner migration
  ([#86](https://github.com/UiPath/coder_eval/pull/86),
  [`57556af`](https://github.com/UiPath/coder_eval/commit/57556af6e47bffcd5fbbb708b9f8b399cceea4c7))

- **criteria**: Make glob path resolution literal-first and ignore-filtered
  ([#65](https://github.com/UiPath/coder_eval/pull/65),
  [`b3bba2b`](https://github.com/UiPath/coder_eval/commit/b3bba2b6c00e3772351b28bf63d5cde9e97b8e7e))

- **criteria**: Split clustered short flags and keep negative numbers positional
  ([#73](https://github.com/UiPath/coder_eval/pull/73),
  [`a7ec3ea`](https://github.com/UiPath/coder_eval/commit/a7ec3eababc907a0220a598d974540eb579a538c))

- **evalboard**: 1/3 — drop de-tagged tasks and score only executed runs
  ([#94](https://github.com/UiPath/coder_eval/pull/94),
  [`ce006c1`](https://github.com/UiPath/coder_eval/commit/ce006c19b594701e90aec1d63cae15b337c0e06d))

- **evalboard**: Path-to-GA shows only still-tagged tasks, scored on runs that executed
  ([#94](https://github.com/UiPath/coder_eval/pull/94),
  [`ce006c1`](https://github.com/UiPath/coder_eval/commit/ce006c19b594701e90aec1d63cae15b337c0e06d))

- **evalboard**: Resync lib/pricing.ts with the authoritative pricing.py table
  ([#94](https://github.com/UiPath/coder_eval/pull/94),
  [`ce006c1`](https://github.com/UiPath/coder_eval/commit/ce006c19b594701e90aec1d63cae15b337c0e06d))

- **sandbox**: Close the remaining record_cli findings from #73
  ([#73](https://github.com/UiPath/coder_eval/pull/73),
  [`a7ec3ea`](https://github.com/UiPath/coder_eval/commit/a7ec3eababc907a0220a598d974540eb579a538c))

- **sandbox**: Repair record_cli defects found reviewing #73
  ([#73](https://github.com/UiPath/coder_eval/pull/73),
  [`a7ec3ea`](https://github.com/UiPath/coder_eval/commit/a7ec3eababc907a0220a598d974540eb579a538c))

- **sandbox**: Stop the recorder dir defeating the PLUGIN_TOOLS_DIR pin
  ([#73](https://github.com/UiPath/coder_eval/pull/73),
  [`a7ec3ea`](https://github.com/UiPath/coder_eval/commit/a7ec3eababc907a0220a598d974540eb579a538c))

### Chores

- Change to centralized managed GitHub pool ([#86](https://github.com/UiPath/coder_eval/pull/86),
  [`57556af`](https://github.com/UiPath/coder_eval/commit/57556af6e47bffcd5fbbb708b9f8b399cceea4c7))

### Documentation

- **harness**: Defer four TS-side evalboard invariants from the path-to-ga fix
  ([#94](https://github.com/UiPath/coder_eval/pull/94),
  [`ce006c1`](https://github.com/UiPath/coder_eval/commit/ce006c19b594701e90aec1d63cae15b337c0e06d))

### Features

- **criteria**: Accept glob patterns in criterion path fields
  ([#65](https://github.com/UiPath/coder_eval/pull/65),
  [`b3bba2b`](https://github.com/UiPath/coder_eval/commit/b3bba2b6c00e3772351b28bf63d5cde9e97b8e7e))

- **evalboard**: 2/3 — surface last-seen and maturity on the Path-to-GA table
  ([#94](https://github.com/UiPath/coder_eval/pull/94),
  [`ce006c1`](https://github.com/UiPath/coder_eval/commit/ce006c19b594701e90aec1d63cae15b337c0e06d))

- **sandbox**: Generate CLI recording shims via record_cli
  ([#73](https://github.com/UiPath/coder_eval/pull/73),
  [`a7ec3ea`](https://github.com/UiPath/coder_eval/commit/a7ec3eababc907a0220a598d974540eb579a538c))


## v0.9.5 (2026-08-05)

### Bug Fixes

- **command-executed**: Keep whole argv-joined payload in shell unwrap
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))

- **command-executed**: Match patterns against shell-normalized commands
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))

- **command-executed**: Narrow command param to str before shell-normalizing
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))

- **command-executed**: Recognize shell wrappers by predicate, not allowlist
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))

- **criteria**: Add present predicate so asserting a switch cannot weaken a guard
  ([#72](https://github.com/UiPath/coder_eval/pull/72),
  [`8574ded`](https://github.com/UiPath/coder_eval/commit/8574dedb02d6e9ab883b042934f89297591e8abd))

- **criteria**: Make cli_called guards fail loud instead of vacuously passing
  ([#72](https://github.com/UiPath/coder_eval/pull/72),
  [`8574ded`](https://github.com/UiPath/coder_eval/commit/8574dedb02d6e9ab883b042934f89297591e8abd))

- **criteria**: Stop ignore_flags re-opening the guard false-PASS
  ([#72](https://github.com/UiPath/coder_eval/pull/72),
  [`8574ded`](https://github.com/UiPath/coder_eval/commit/8574dedb02d6e9ab883b042934f89297591e8abd))

- **early-stop**: Address PR review — trajectory parity, reason determinism, doc restore
  ([#78](https://github.com/UiPath/coder_eval/pull/78),
  [`4cf8092`](https://github.com/UiPath/coder_eval/commit/4cf80920422e25fec663ef93e483902bdeffad24))

- **lint**: Derive CE030 criteria from the source union literal, not runtime
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))

- **lint**: Enumerate in-tree criteria by module attribute, not the union
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))

- **lint**: Scope CE030 criterion parity to in-tree criteria only
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))

- **reports**: Explicit return on every early_stop_gate_note path (CodeQL py/mixed-returns)
  ([#78](https://github.com/UiPath/coder_eval/pull/78),
  [`4cf8092`](https://github.com/UiPath/coder_eval/commit/4cf80920422e25fec663ef93e483902bdeffad24))

- **reports**: Pre-initialize the gate note so CodeQL sees it bound on every path
  ([#78](https://github.com/UiPath/coder_eval/pull/78),
  [`4cf8092`](https://github.com/UiPath/coder_eval/commit/4cf80920422e25fec663ef93e483902bdeffad24))

### Chores

- **deps-dev**: Bump postcss from 8.5.18 to 8.5.23 in /evalboard
  ([#75](https://github.com/UiPath/coder_eval/pull/75),
  [`cdced15`](https://github.com/UiPath/coder_eval/commit/cdced152dea732096dcff939c45e7d7c927c2a5a))

### Documentation

- Surface the Marketplace listing and make the Action quickstarts self-sufficient
  ([#80](https://github.com/UiPath/coder_eval/pull/80),
  [`401245a`](https://github.com/UiPath/coder_eval/commit/401245ad14055c1da5d7b594e506686c59cedce7))

- **command-executed**: Document shell-normalization contract + gate it (CE030)
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))

### Features

- **criteria**: Add cli_called for structured invocation matching
  ([#72](https://github.com/UiPath/coder_eval/pull/72),
  [`8574ded`](https://github.com/UiPath/coder_eval/commit/8574dedb02d6e9ab883b042934f89297591e8abd))

- **criteria**: Match a flag across spellings with FlagMatch.aliases
  ([#72](https://github.com/UiPath/coder_eval/pull/72),
  [`8574ded`](https://github.com/UiPath/coder_eval/commit/8574dedb02d6e9ab883b042934f89297591e8abd))

- **early-stop**: Per-criterion arming via stop_early blocks on live criteria
  ([#78](https://github.com/UiPath/coder_eval/pull/78),
  [`4cf8092`](https://github.com/UiPath/coder_eval/commit/4cf80920422e25fec663ef93e483902bdeffad24))

### Refactoring

- **command-executed**: Total _match_haystacks, shared window, memoized
  ([#77](https://github.com/UiPath/coder_eval/pull/77),
  [`7abd080`](https://github.com/UiPath/coder_eval/commit/7abd08098146067890e16740c37239c2e0009a24))


## v0.9.4 (2026-08-04)

### Bug Fixes

- **litellm**: Pin litellm[proxy]==1.95.0 + fastapi==0.140.0 for proxy startup
  ([#76](https://github.com/UiPath/coder_eval/pull/76),
  [`f2f8580`](https://github.com/UiPath/coder_eval/commit/f2f85807cff3376b7201d5d5b2f9e1c4874220d9))

- **litellm**: Pin proxy deps (litellm 1.95.0 + fastapi 0.140.0) to fix startup crash
  ([#76](https://github.com/UiPath/coder_eval/pull/76),
  [`f2f8580`](https://github.com/UiPath/coder_eval/commit/f2f85807cff3376b7201d5d5b2f9e1c4874220d9))

### Chores

- **action**: Rename Marketplace listing to coder_eval, add author
  ([`a9c274d`](https://github.com/UiPath/coder_eval/commit/a9c274d918114df5229b20e9c65a4ce620b9f9ed))

### Documentation

- **litellm**: Surface the proxy dep-pin override vars in start script
  ([#76](https://github.com/UiPath/coder_eval/pull/76),
  [`f2f8580`](https://github.com/UiPath/coder_eval/commit/f2f85807cff3376b7201d5d5b2f9e1c4874220d9))

### Refactoring

- **litellm**: Address PR review — pin SSOT guard, rename, doc ripple
  ([#76](https://github.com/UiPath/coder_eval/pull/76),
  [`f2f8580`](https://github.com/UiPath/coder_eval/commit/f2f85807cff3376b7201d5d5b2f9e1c4874220d9))


## v0.9.3 (2026-08-04)

### Bug Fixes

- **early-stop**: Address PR review — polarity-blind budget, pass_threshold displacement,
  gate-semantic split ([#74](https://github.com/UiPath/coder_eval/pull/74),
  [`800ac77`](https://github.com/UiPath/coder_eval/commit/800ac7730e53a0ce9e9128b42ea91f0030d01f89))

### Chores

- **deps**: Bump aiohttp 3.14.1→3.14.3, cryptography 49.0.0→50.0.0
  ([#74](https://github.com/UiPath/coder_eval/pull/74),
  [`800ac77`](https://github.com/UiPath/coder_eval/commit/800ac7730e53a0ce9e9128b42ea91f0030d01f89))

### Features

- **early-stop**: Weighted ceiling/floor bounds + decision-step budget
  ([#74](https://github.com/UiPath/coder_eval/pull/74),
  [`800ac77`](https://github.com/UiPath/coder_eval/commit/800ac7730e53a0ce9e9128b42ea91f0030d01f89))


## v0.9.2 (2026-07-31)

### Bug Fixes

- **cost**: A task timeout with no preserved turn is unrecorded spend, not free
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **cost**: Book spend on the error and timeout paths, flag what is unpriced
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **cost**: Flag every hard-killed task as a cost floor, not just the empty ones
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **evalboard**: Honest scoped counts, and one definition of a run's scope
  ([#69](https://github.com/UiPath/coder_eval/pull/69),
  [`0bdac0b`](https://github.com/UiPath/coder_eval/commit/0bdac0b2bab0d9f2937a2ddc5e54b26d110a56d1))

- **litellm**: Gate cost_log_tags on agent capability, not route (fixes non-Claude crash)
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **litellm**: Make the orphaned-spend warning actually fire
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **litellm**: Per-attempt cost-log scoping + single run-id accessor + no-match warning
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **litellm**: Pin each open-weight model to a vetted provider set (no silent fallback)
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **litellm**: Proxy-authoritative token buckets + all-priced gate + transactional join
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **litellm**: Sanitize cost headers, reject non-finite cost, drop debug scaffolding
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **orchestrator**: Recover the in-flight turn's spend on a hard kill
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **pricing**: Add the claude-opus-5 rate so killed turns stop booking zero
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **pricing**: Add the five unpriced codex tiers still on OpenAI's rate card
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **pricing**: Correct every wrong rate-card entry and close the alias gaps
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **pricing**: Refresh the rate card and correct gemini-3-flash-preview
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **reports**: Count errors as misses and stop losing cost on error paths
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **reports**: Count errors as misses in one canonical pass rate
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

### Code Style

- **evalboard**: Drop the swatch dots and the scope caption from the header
  ([#69](https://github.com/UiPath/coder_eval/pull/69),
  [`0bdac0b`](https://github.com/UiPath/coder_eval/commit/0bdac0b2bab0d9f2937a2ddc5e54b26d110a56d1))

### Documentation

- **cost**: Describe the per-turn backfill as the net it is
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **cost**: Describe the unpriced-crash mechanism accurately and keep comments framework-general
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **litellm**: Correct the cost contract after cutting per-message distribution
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **litellm**: Document LITELLM_COST_LOG wiring + correct the reconciliation-cost contract
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

### Features

- **cost**: Publish one accurate total on every reporting surface
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **docker**: Bind-mount the LiteLLM cost log so --driver docker joins actual cost
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **evalboard**: Compare every harness on the overview, and scope the whole page to one
  ([#69](https://github.com/UiPath/coder_eval/pull/69),
  [`0bdac0b`](https://github.com/UiPath/coder_eval/commit/0bdac0b2bab0d9f2937a2ddc5e54b26d110a56d1))

- **evalboard**: Compare harnesses on the overview, and identify each run
  ([#69](https://github.com/UiPath/coder_eval/pull/69),
  [`0bdac0b`](https://github.com/UiPath/coder_eval/commit/0bdac0b2bab0d9f2937a2ddc5e54b26d110a56d1))

- **evalboard**: Lift the harness scope to the page header, in vendor colors
  ([#69](https://github.com/UiPath/coder_eval/pull/69),
  [`0bdac0b`](https://github.com/UiPath/coder_eval/commit/0bdac0b2bab0d9f2937a2ddc5e54b26d110a56d1))

- **evalboard**: Make each turn's provider-call table a collapsed dropdown
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **evalboard**: Mark a partly-priced run total as a floor, not the bill
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **evalboard**: One set of pass-rate cutoffs, and a run table that pages through all history
  ([#69](https://github.com/UiPath/coder_eval/pull/69),
  [`0bdac0b`](https://github.com/UiPath/coder_eval/commit/0bdac0b2bab0d9f2937a2ddc5e54b26d110a56d1))

- **evalboard**: Per-call cost/cache table from provider_call_costs (replaces inline)
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **evalboard**: Read the canonical pass rate and surface incomplete cost
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **evalboard**: Say which harness, model, and framework version a run used
  ([#69](https://github.com/UiPath/coder_eval/pull/69),
  [`0bdac0b`](https://github.com/UiPath/coder_eval/commit/0bdac0b2bab0d9f2937a2ddc5e54b26d110a56d1))

- **litellm**: Actual per-call cost + cache accounting for the open-weight backend
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

### Refactoring

- **cost**: Correct the simulator-cost bound and drop the unread variant error share
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **cost**: Cut the commentary and drop unreachable rate-card keys
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **cost**: Define the unpriced-row test once, and only for new runs
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **cost**: Total_cost_usd means the whole bill everywhere
  ([#63](https://github.com/UiPath/coder_eval/pull/63),
  [`93c7fc0`](https://github.com/UiPath/coder_eval/commit/93c7fc086bbefe74e25625dd8b77106bef736c09))

- **evalboard**: Call the UiPath harness Delegate
  ([#69](https://github.com/UiPath/coder_eval/pull/69),
  [`0bdac0b`](https://github.com/UiPath/coder_eval/commit/0bdac0b2bab0d9f2937a2ddc5e54b26d110a56d1))

- **litellm**: Cut per-message distribution; turn-level join + per-call audit record
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **litellm**: Drop the provider field/column — unavailable on the streaming path
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

- **litellm**: Stream the cost log + de-duplicate the OpenRouter config comment
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))

### Testing

- **litellm**: Cover config shape, join ordering, and defensive cost branches
  ([#66](https://github.com/UiPath/coder_eval/pull/66),
  [`4131a2a`](https://github.com/UiPath/coder_eval/commit/4131a2a2983c347023927c66c04756595c3dbceb))


## v0.9.1 (2026-07-29)

### Features

- **agents**: Extend cooperative early stop to codex and antigravity
  ([`b849421`](https://github.com/UiPath/coder_eval/commit/b8494218af6870feff2a9809e3050e96da849cd8))


## v0.9.0 (2026-07-28)

### Features

- **criteria**: Async-primary BaseCriterion contract with CheckerMisuseError escalation
  ([#60](https://github.com/UiPath/coder_eval/pull/60))

## v0.8.10 (2026-07-24)

### Bug Fixes

- Remove dead SimulationConfig.parallel_trials; add CE031 to guard the class
  ([`947acd3`](https://github.com/UiPath/coder_eval/commit/947acd34a4f0451c69cb7bf0eb863127b9995f76))

- **early-stop**: Add stop_when 'auto' — per-instance arming + pass-armed-subset stop rule
  ([#51](https://github.com/UiPath/coder_eval/pull/51),
  [`08e21e6`](https://github.com/UiPath/coder_eval/commit/08e21e67b67fdab84d26b8a0e5551e04289d92a8))

- **early-stop**: Defer fail-stop while a pass-armed criterion is undecided
  ([#51](https://github.com/UiPath/coder_eval/pull/51),
  [`08e21e6`](https://github.com/UiPath/coder_eval/commit/08e21e67b67fdab84d26b8a0e5551e04289d92a8))

- **early-stop**: Return assert_never explicitly to satisfy CodeQL
  ([#51](https://github.com/UiPath/coder_eval/pull/51),
  [`08e21e6`](https://github.com/UiPath/coder_eval/commit/08e21e67b67fdab84d26b8a0e5551e04289d92a8))

- **reports**: Code review fixes for the JUnit CI gate
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

- **reports**: JUnit CI-gate review fixes + CE027 env-var lint
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

- **reports**: Make skipped-task JUnit names platform-independent
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

### Chores

- Re-trigger CI (GitHub dropped the force-push event)
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

- **deps**: Lock defusedxml (dev-only, test-side XML parsing)
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

### Continuous Integration

- Disable Docs gh-pages auto-publish on push (Pages not enabled yet)
  ([`c289d46`](https://github.com/UiPath/coder_eval/commit/c289d46c5cec269f205224e4dfce27affab5557e))

### Documentation

- 1/8 — add DATASETS.md and a task-schema dataset: section
  ([`e3d37ac`](https://github.com/UiPath/coder_eval/commit/e3d37ac793e6f12c020b71a4ed19df2279b4b2c1))

- 2/8 — retire BYOD.md into DOCKER_ISOLATION.md
  ([`1a4a2a5`](https://github.com/UiPath/coder_eval/commit/1a4a2a5893639d14832dbd1614163aa7c18bf70a))

- 3/8 — one complete run_limits reference; document skip
  ([`bcb7e24`](https://github.com/UiPath/coder_eval/commit/bcb7e24132c229114efe9a38281a37e736d83312))

- 4/8 — add DIALOG_MODE.md and correct four stale simulation claims
  ([`18dcbe9`](https://github.com/UiPath/coder_eval/commit/18dcbe95d156856149538406ededc8c75ec594f8))

- 5/8 — fix prompt_mutations example; add CE029
  ([`b524009`](https://github.com/UiPath/coder_eval/commit/b5240099c58f5b50c7b5fe531a12f1f8b98aec29))

- 7/8 — generate flat indexes from the mkdocs nav; add CE028
  ([`1514bcb`](https://github.com/UiPath/coder_eval/commit/1514bcb8f075ed48f2857a84269513c60878ea81))

- Add CI Gate reference (GitHub Action + JUnit) and wire into indexes
  ([`b8c6301`](https://github.com/UiPath/coder_eval/commit/b8c63018bd93ba91751511d95f4af96a444d9873))

- Agent guides, extending & report-schema references, and fixes
  ([`ce74824`](https://github.com/UiPath/coder_eval/commit/ce74824bde2b5322dc745bace045e1806f77324b))

- Fold nav long tail into one Advanced group; align index ordering
  ([`e2ff053`](https://github.com/UiPath/coder_eval/commit/e2ff0539af8c9e3e6deb85c0a0124c0232224033))

- Point docs links to coder-eval.com/docs; drop Ruff badge
  ([`60430e5`](https://github.com/UiPath/coder_eval/commit/60430e5e857f0af6fbf08cde00f0621de4610562))

- Point pyproject Documentation URL to coder-eval.com/docs
  ([`be39df2`](https://github.com/UiPath/coder_eval/commit/be39df23c8ba1a0f6f945dc99e3827eb5d6f2772))

- Reword CODER_EVAL_RAW_SDK_LOG to prose form (satisfy CE027)
  ([`d7d5b59`](https://github.com/UiPath/coder_eval/commit/d7d5b59b990127810fcfe33272f3ff733a9498cd))

- Use the brand name "Coder Eval" in prose and titles
  ([`821f11b`](https://github.com/UiPath/coder_eval/commit/821f11bf94762f6578913090568f5b092e237596))

### Features

- Packaged CI gate — JUnit XML output + composite GitHub Action
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

- **action**: Generic env passthrough + minimum-task-score gate
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

- **ci**: 3/3 — publish composite action, release automation, PR dogfood
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

- **cli**: 2/3 — wire run --junit-xml and report -f junit
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

- **reports**: 1/3 — add reports_junit.py disk-driven JUnit XML writer
  ([#37](https://github.com/UiPath/coder_eval/pull/37),
  [`74db6fa`](https://github.com/UiPath/coder_eval/commit/74db6facfea6f898af4db6709e563d90af0d7b30))

### Testing

- 6/8 — CE030 documents-or-exempts model fields
  ([`c9a3b16`](https://github.com/UiPath/coder_eval/commit/c9a3b160deeec385386a7009812025bc26021363))


## v0.8.9 (2026-07-23)

### Bug Fixes

- Code review fixes for welch-t-test-exact ([#38](https://github.com/UiPath/coder_eval/pull/38),
  [`6df6e9b`](https://github.com/UiPath/coder_eval/commit/6df6e9bb1f3bd009592185ec3473e8f2e67d3816))

- Render weight:0 criteria as informational on every display surface
  ([#34](https://github.com/UiPath/coder_eval/pull/34),
  [`9a34e90`](https://github.com/UiPath/coder_eval/commit/9a34e90bba2854316149cad61613a75dd3bd91e4))

- Weight:0 un-gates criteria (informational criteria)
  ([#34](https://github.com/UiPath/coder_eval/pull/34),
  [`9a34e90`](https://github.com/UiPath/coder_eval/commit/9a34e90bba2854316149cad61613a75dd3bd91e4))

- Weight:0 un-gates criteria and renders as informational
  ([#34](https://github.com/UiPath/coder_eval/pull/34),
  [`9a34e90`](https://github.com/UiPath/coder_eval/commit/9a34e90bba2854316149cad61613a75dd3bd91e4))

- **early-stop**: Decide skill activation on the tool call, not its result
  ([#43](https://github.com/UiPath/coder_eval/pull/43),
  [`d34aa97`](https://github.com/UiPath/coder_eval/commit/d34aa97416ae3af09d09cdf78cb6607b4e2e6f7c))

- **early-stop**: Latch skill activation on any engagement, not first
  ([#43](https://github.com/UiPath/coder_eval/pull/43),
  [`d34aa97`](https://github.com/UiPath/coder_eval/commit/d34aa97416ae3af09d09cdf78cb6607b4e2e6f7c))

- **evalboard**: Match watchlist skeleton header to avoid layout shift
  ([#45](https://github.com/UiPath/coder_eval/pull/45),
  [`acc1c86`](https://github.com/UiPath/coder_eval/commit/acc1c86bc97b80383ce1ef402356853447088e4a))

- **reports**: 1/2 — exact Student-t p-values in welch_t_test
  ([#38](https://github.com/UiPath/coder_eval/pull/38),
  [`6df6e9b`](https://github.com/UiPath/coder_eval/commit/6df6e9bb1f3bd009592185ec3473e8f2e67d3816))

- **reports**: Exact Student-t p-values and a paired comparison section
  ([#38](https://github.com/UiPath/coder_eval/pull/38),
  [`6df6e9b`](https://github.com/UiPath/coder_eval/commit/6df6e9bb1f3bd009592185ec3473e8f2e67d3816))

- **reports**: Fail loud on t* overflow; surface excluded paired tasks
  ([#38](https://github.com/UiPath/coder_eval/pull/38),
  [`6df6e9b`](https://github.com/UiPath/coder_eval/commit/6df6e9bb1f3bd009592185ec3473e8f2e67d3816))

- **reports**: One source of truth for variant series and paired stats
  ([#38](https://github.com/UiPath/coder_eval/pull/38),
  [`6df6e9b`](https://github.com/UiPath/coder_eval/commit/6df6e9bb1f3bd009592185ec3473e8f2e67d3816))

- **reports**: Validate confidence and n_resamples in bootstrap_mean_ci
  ([#38](https://github.com/UiPath/coder_eval/pull/38),
  [`6df6e9b`](https://github.com/UiPath/coder_eval/commit/6df6e9bb1f3bd009592185ec3473e8f2e67d3816))

### Chores

- **harness**: Defer two guards from the welch-t-test-exact run
  ([#38](https://github.com/UiPath/coder_eval/pull/38),
  [`6df6e9b`](https://github.com/UiPath/coder_eval/commit/6df6e9bb1f3bd009592185ec3473e8f2e67d3816))

### Documentation

- Add adopter issue template and ADOPTERS.md ([#40](https://github.com/UiPath/coder_eval/pull/40),
  [`bfbed4e`](https://github.com/UiPath/coder_eval/commit/bfbed4e4a2ca857167fac2cb15462b7159e97684))

- Switch multi-model review from codex to gpt-5 alias
  ([#36](https://github.com/UiPath/coder_eval/pull/36),
  [`0a3f2a7`](https://github.com/UiPath/coder_eval/commit/0a3f2a71a0a1e1e56f42a668fff57bac06eb99ec))

### Features

- **evalboard**: Make all pages harness-aware and stream tables
  ([#45](https://github.com/UiPath/coder_eval/pull/45),
  [`acc1c86`](https://github.com/UiPath/coder_eval/commit/acc1c86bc97b80383ce1ef402356853447088e4a))

- **evalboard**: Make analytics surfaces harness-aware and stream tables
  ([#45](https://github.com/UiPath/coder_eval/pull/45),
  [`acc1c86`](https://github.com/UiPath/coder_eval/commit/acc1c86bc97b80383ce1ef402356853447088e4a))

- **evalboard**: Scope task trends to one harness
  ([#45](https://github.com/UiPath/coder_eval/pull/45),
  [`acc1c86`](https://github.com/UiPath/coder_eval/commit/acc1c86bc97b80383ce1ef402356853447088e4a))

- **reports**: 2/2 — add a Paired Comparison section to experiment reports
  ([#38](https://github.com/UiPath/coder_eval/pull/38),
  [`6df6e9b`](https://github.com/UiPath/coder_eval/commit/6df6e9bb1f3bd009592185ec3473e8f2e67d3816))

### Refactoring

- **evalboard**: Address review nits on harness plumbing
  ([#45](https://github.com/UiPath/coder_eval/pull/45),
  [`acc1c86`](https://github.com/UiPath/coder_eval/commit/acc1c86bc97b80383ce1ef402356853447088e4a))

### Testing

- **early-stop**: Cover second-review items (two-AgentStart, golden corpus, parity)
  ([#43](https://github.com/UiPath/coder_eval/pull/43),
  [`d34aa97`](https://github.com/UiPath/coder_eval/commit/d34aa97416ae3af09d09cdf78cb6607b4e2e6f7c))


## v0.8.8 (2026-07-22)

### Bug Fixes

- **codex**: Create CODEX_HOME before pinning it in the app-server env
  ([#39](https://github.com/UiPath/coder_eval/pull/39),
  [`8d98b91`](https://github.com/UiPath/coder_eval/commit/8d98b912ae4767904c7d1c395913c3d0aaec6c66))

### Documentation

- Add Website badge and point PyPI Homepage at coder-eval.com
  ([#41](https://github.com/UiPath/coder_eval/pull/41),
  [`0551534`](https://github.com/UiPath/coder_eval/commit/055153409d86b8d537bba73ef7ed58dfd17fee26))


## v0.8.7 (2026-07-22)

### Bug Fixes

- Detect Windows skill paths in telemetry ([#24](https://github.com/UiPath/coder_eval/pull/24),
  [`c57a6b0`](https://github.com/UiPath/coder_eval/commit/c57a6b0408ef116177b15bc9b09a768096aaa33f))

- **agents**: Run codex + antigravity harnesses on the tempdir/host path
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

- **antigravity**: Pin google-antigravity 0.1.7 to load on glibc 2.35
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

- **codex**: Always run full-access; drop the in-process OS sandbox
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

- **codex**: Cover zsh login shells (macOS default) in the mock-PATH home shim
  ([#26](https://github.com/UiPath/coder_eval/pull/26),
  [`73f0db2`](https://github.com/UiPath/coder_eval/commit/73f0db24df0b67f82d46e3bf15c85a21837237ef))

- **codex**: Keep mock CLIs shadowed in bash login shells
  ([#26](https://github.com/UiPath/coder_eval/pull/26),
  [`73f0db2`](https://github.com/UiPath/coder_eval/commit/73f0db24df0b67f82d46e3bf15c85a21837237ef))

- **codex**: Make login-shell temp-home lifecycle exception-safe incl. kill_sync
  ([#26](https://github.com/UiPath/coder_eval/pull/26),
  [`73f0db2`](https://github.com/UiPath/coder_eval/commit/73f0db24df0b67f82d46e3bf15c85a21837237ef))

- **codex**: Restore mock-CLI PATH prepend in login shells via per-task HOME profile
  ([#26](https://github.com/UiPath/coder_eval/pull/26),
  [`73f0db2`](https://github.com/UiPath/coder_eval/commit/73f0db24df0b67f82d46e3bf15c85a21837237ef))

- **codex**: Restore original HOME inside generated login-shell profile
  ([#26](https://github.com/UiPath/coder_eval/pull/26),
  [`73f0db2`](https://github.com/UiPath/coder_eval/commit/73f0db24df0b67f82d46e3bf15c85a21837237ef))

- **codex**: Use full-access sandbox on coder_eval-managed tempdir path
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

- **deps**: Bump pyasn1 to 0.6.4 for GHSA-8ppf-4f7h-5ppj / GHSA-hm4w-wwcw-mr6r
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

### Chores

- **deps**: Bump pyasn1 0.6.3 -> 0.6.4 (GHSA-8ppf-4f7h-5ppj, GHSA-hm4w-wwcw-mr6r)
  ([#32](https://github.com/UiPath/coder_eval/pull/32),
  [`f1f4f9f`](https://github.com/UiPath/coder_eval/commit/f1f4f9fba2bd034a271e50fc1a95bcc74c2ac19b))

- **deps**: Upgrade agent SDKs to latest (claude 0.2.124, codex 0.144.4)
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

### Continuous Integration

- **release**: Publish a prerelease from a non-main branch
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

### Documentation

- Add MkDocs docs site, comparison page, and SEO metadata
  ([#32](https://github.com/UiPath/coder_eval/pull/32),
  [`f1f4f9f`](https://github.com/UiPath/coder_eval/commit/f1f4f9fba2bd034a271e50fc1a95bcc74c2ac19b))

- Address PR review — Coder Eval naming, cleaner table, gh-deploy workflow
  ([#32](https://github.com/UiPath/coder_eval/pull/32),
  [`f1f4f9f`](https://github.com/UiPath/coder_eval/commit/f1f4f9fba2bd034a271e50fc1a95bcc74c2ac19b))

- Address review — git identity for gh-pages, single strict deploy, table glyphs, uv tool install in
  Tutorial 01 ([#32](https://github.com/UiPath/coder_eval/pull/32),
  [`f1f4f9f`](https://github.com/UiPath/coder_eval/commit/f1f4f9fba2bd034a271e50fc1a95bcc74c2ac19b))

### Refactoring

- **codex**: Drop dead sandbox branch + honest full-access messaging
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

### Testing

- Accept sandbox_managed kwarg in agent test doubles
  ([#33](https://github.com/UiPath/coder_eval/pull/33),
  [`04498a9`](https://github.com/UiPath/coder_eval/commit/04498a96f6b9ac0cc5c73f36e73a361f3f3fa0ae))

- **codex**: Pin start-to-CodexConfig env composition and tidy test imports
  ([#26](https://github.com/UiPath/coder_eval/pull/26),
  [`73f0db2`](https://github.com/UiPath/coder_eval/commit/73f0db24df0b67f82d46e3bf15c85a21837237ef))


## v0.8.6 (2026-07-20)

### Features

- Add Sonnet 5 + GPT-5.6 pricing; default antigravity to gemini-3.5-flash
  ([#31](https://github.com/UiPath/coder_eval/pull/31),
  [`4c40acd`](https://github.com/UiPath/coder_eval/commit/4c40acd64482e9ffcec66b61ac2aab57b5c89f6f))


## v0.8.5 (2026-07-20)

### Bug Fixes

- **deps**: Bump mcp to >=1.28.1 for CVE-2026-52869/52870/59950
  ([#25](https://github.com/UiPath/coder_eval/pull/25),
  [`fb1ad4c`](https://github.com/UiPath/coder_eval/commit/fb1ad4cba2973414a6a883468f62c908deee532b))

- **orchestration**: Isolate per-task config-resolution failures from the suite
  ([#25](https://github.com/UiPath/coder_eval/pull/25),
  [`fb1ad4c`](https://github.com/UiPath/coder_eval/commit/fb1ad4cba2973414a6a883468f62c908deee532b))

- **orchestration**: Normalize the all-fail config-resolution abort to ValueError
  ([#25](https://github.com/UiPath/coder_eval/pull/25),
  [`fb1ad4c`](https://github.com/UiPath/coder_eval/commit/fb1ad4cba2973414a6a883468f62c908deee532b))

- **orchestration**: Re-raise ValueError verbatim in the all-fail abort
  ([#25](https://github.com/UiPath/coder_eval/pull/25),
  [`fb1ad4c`](https://github.com/UiPath/coder_eval/commit/fb1ad4cba2973414a6a883468f62c908deee532b))

- **orchestrator**: Interrupt-proof teardown so a timeout can't drop task.json
  ([#29](https://github.com/UiPath/coder_eval/pull/29),
  [`89ec0d0`](https://github.com/UiPath/coder_eval/commit/89ec0d0eda74616d21a87302680e3099473119bc))

- **sandbox**: Prune capture-ignored entries on every preservation path; interrupt-proof teardown
  ([#29](https://github.com/UiPath/coder_eval/pull/29),
  [`89ec0d0`](https://github.com/UiPath/coder_eval/commit/89ec0d0eda74616d21a87302680e3099473119bc))

### Chores

- **evalboard**: Address npm Dependabot alerts ([#18](https://github.com/UiPath/coder_eval/pull/18),
  [`3d5e7b7`](https://github.com/UiPath/coder_eval/commit/3d5e7b7d2358e10d95d59487c54596df7da1bef2))

- **evalboard**: Batch github-actions bumps into one grouped PR
  ([#18](https://github.com/UiPath/coder_eval/pull/18),
  [`3d5e7b7`](https://github.com/UiPath/coder_eval/commit/3d5e7b7d2358e10d95d59487c54596df7da1bef2))

### Documentation

- **orchestrator**: Correct teardown comment to scope of the fix
  ([#29](https://github.com/UiPath/coder_eval/pull/29),
  [`89ec0d0`](https://github.com/UiPath/coder_eval/commit/89ec0d0eda74616d21a87302680e3099473119bc))

### Features

- **evalboard**: Show conversation transcript for simulation tasks
  ([#23](https://github.com/UiPath/coder_eval/pull/23),
  [`252722a`](https://github.com/UiPath/coder_eval/commit/252722ab17edf3dbc1b68a7ca3a357b2dd3cb0d3))

### Refactoring

- **orchestrator**: Trim to interrupt-proof teardown; drop preservation-prune
  ([#29](https://github.com/UiPath/coder_eval/pull/29),
  [`89ec0d0`](https://github.com/UiPath/coder_eval/commit/89ec0d0eda74616d21a87302680e3099473119bc))


## v0.8.4 (2026-07-13)

### Bug Fixes

- **deps**: Upgrade click to 8.4.2 to resolve PYSEC-2026-2132
  ([#19](https://github.com/UiPath/coder_eval/pull/19),
  [`a240d4e`](https://github.com/UiPath/coder_eval/commit/a240d4e2f8b970665743d0dc3d212c6c8e8a30ac))

- **deps**: Upgrade click to 8.4.2 to resolve PYSEC-2026-2132
  ([#20](https://github.com/UiPath/coder_eval/pull/20),
  [`bba8645`](https://github.com/UiPath/coder_eval/commit/bba8645fc3f6c7b6e9784af496641ac0eaf8bede))

- **evalboard**: Address search-box code review comments
  ([#13](https://github.com/UiPath/coder_eval/pull/13),
  [`382d80d`](https://github.com/UiPath/coder_eval/commit/382d80d4a84da39327b0196c97c01a367f094c0e))

- **evalboard**: Fix search bar clear issue ([#13](https://github.com/UiPath/coder_eval/pull/13),
  [`382d80d`](https://github.com/UiPath/coder_eval/commit/382d80d4a84da39327b0196c97c01a367f094c0e))

- **evalboard**: Prevent search bar from resetting mid-type
  ([#13](https://github.com/UiPath/coder_eval/pull/13),
  [`382d80d`](https://github.com/UiPath/coder_eval/commit/382d80d4a84da39327b0196c97c01a367f094c0e))

- **sandbox**: Exclude home-dir dotfiles from capture_to artifacts
  ([#19](https://github.com/UiPath/coder_eval/pull/19),
  [`a240d4e`](https://github.com/UiPath/coder_eval/commit/a240d4e2f8b970665743d0dc3d212c6c8e8a30ac))

- **sandbox**: Extend capture_to denylist with credential stores
  ([#19](https://github.com/UiPath/coder_eval/pull/19),
  [`a240d4e`](https://github.com/UiPath/coder_eval/commit/a240d4e2f8b970665743d0dc3d212c6c8e8a30ac))

### Code Style

- Fix ruff formatting in _WORKSPACE_CAPTURE_IGNORE
  ([#19](https://github.com/UiPath/coder_eval/pull/19),
  [`a240d4e`](https://github.com/UiPath/coder_eval/commit/a240d4e2f8b970665743d0dc3d212c6c8e8a30ac))

### Documentation

- **readme**: Clarify framing before hero gif ([#16](https://github.com/UiPath/coder_eval/pull/16),
  [`b7dee1c`](https://github.com/UiPath/coder_eval/commit/b7dee1c0616d9a98dc98432ca066c1a8c9264ef4))

- **readme**: Reframe title toward agents & their skills
  ([#16](https://github.com/UiPath/coder_eval/pull/16),
  [`b7dee1c`](https://github.com/UiPath/coder_eval/commit/b7dee1c0616d9a98dc98432ca066c1a8c9264ef4))

### Features

- **early-stop**: Opt-in early stop once armed criteria are decided
  ([#14](https://github.com/UiPath/coder_eval/pull/14),
  [`b0c1ade`](https://github.com/UiPath/coder_eval/commit/b0c1ade364119573f172e4d64ee3fff0a387db32))

### Testing

- **sandbox**: Cover home-dir dotfile exclusion in capture_to
  ([#19](https://github.com/UiPath/coder_eval/pull/19),
  [`a240d4e`](https://github.com/UiPath/coder_eval/commit/a240d4e2f8b970665743d0dc3d212c6c8e8a30ac))


## v0.8.3 (2026-07-09)

### Bug Fixes

- **evalboard**: Fall back to agent_config type when run_config omits harness
  ([#10](https://github.com/UiPath/coder_eval/pull/10),
  [`59a240c`](https://github.com/UiPath/coder_eval/commit/59a240c3d87d3ec4aa7f43a77673dd0561a0e006))

### Continuous Integration

- Remove Azure Artifacts publishing ([#11](https://github.com/UiPath/coder_eval/pull/11),
  [`2a5124f`](https://github.com/UiPath/coder_eval/commit/2a5124f2c2c8b4151b83a2a9ff2c0bc464683a34))

- Restore auto-bump release (semantic-release + app token)
  ([#12](https://github.com/UiPath/coder_eval/pull/12),
  [`0b9d378`](https://github.com/UiPath/coder_eval/commit/0b9d378e5a99a878a211046a9a9a9ab7f40faaa4))

### Features

- **evalboard**: Add a Harness (RunConfig) column to the runs tables
  ([#10](https://github.com/UiPath/coder_eval/pull/10),
  [`59a240c`](https://github.com/UiPath/coder_eval/commit/59a240c3d87d3ec4aa7f43a77673dd0561a0e006))

- **evalboard**: Add Gemini rates to the frontend pricing table
  ([#10](https://github.com/UiPath/coder_eval/pull/10),
  [`59a240c`](https://github.com/UiPath/coder_eval/commit/59a240c3d87d3ec4aa7f43a77673dd0561a0e006))

- **evalboard**: Show harness as a vendor logo (internal, main table only)
  ([#10](https://github.com/UiPath/coder_eval/pull/10),
  [`59a240c`](https://github.com/UiPath/coder_eval/commit/59a240c3d87d3ec4aa7f43a77673dd0561a0e006))

- **evalboard**: Show the harness (RunConfig) column on the runs tables
  ([#10](https://github.com/UiPath/coder_eval/pull/10),
  [`59a240c`](https://github.com/UiPath/coder_eval/commit/59a240c3d87d3ec4aa7f43a77673dd0561a0e006))


## v0.8.2 (2026-07-07)

### Bug Fixes

- **antigravity**: Apply env_path_prepend so mock CLIs shadow real ones
  ([#487](https://github.com/UiPath/coder_eval/pull/487),
  [`412d28f`](https://github.com/UiPath/coder_eval/commit/412d28fab21221ce1d3d272f392fc87eee93fc33))

- **antigravity**: Take harness-spawn lock unconditionally so no-prepend spawns wait out
  mutated-PATH windows ([#487](https://github.com/UiPath/coder_eval/pull/487),
  [`412d28f`](https://github.com/UiPath/coder_eval/commit/412d28fab21221ce1d3d272f392fc87eee93fc33))

- **ci**: Restore claude-pr-review git-fetch auth broken by persist-credentials
  ([#485](https://github.com/UiPath/coder_eval/pull/485),
  [`155ecb2`](https://github.com/UiPath/coder_eval/commit/155ecb2b61cfd609b5b5e6dc8470536860fc42b1))

### Continuous Integration

- Address PR #485 review — helper host-scoping, test linkage, doc version drift
  ([#485](https://github.com/UiPath/coder_eval/pull/485),
  [`155ecb2`](https://github.com/UiPath/coder_eval/commit/155ecb2b61cfd609b5b5e6dc8470536860fc42b1))

### Documentation

- Add Docker isolation tutorial (04) + venv activation note
  ([#482](https://github.com/UiPath/coder_eval/pull/482),
  [`47b3e0b`](https://github.com/UiPath/coder_eval/commit/47b3e0bbbd9e2b05f340571869f1e4324d226424))

- Add docker isolation tutorials ([#482](https://github.com/UiPath/coder_eval/pull/482),
  [`47b3e0b`](https://github.com/UiPath/coder_eval/commit/47b3e0bbbd9e2b05f340571869f1e4324d226424))

- Optimize README + pyproject for discoverability
  ([#485](https://github.com/UiPath/coder_eval/pull/485),
  [`155ecb2`](https://github.com/UiPath/coder_eval/commit/155ecb2b61cfd609b5b5e6dc8470536860fc42b1))

- OSS discoverability + packaging metadata, and a claude-pr-review CI fix
  ([#485](https://github.com/UiPath/coder_eval/pull/485),
  [`155ecb2`](https://github.com/UiPath/coder_eval/commit/155ecb2b61cfd609b5b5e6dc8470536860fc42b1))

- OSS-readiness follow-ups — version drift, positioning, PyPI install
  ([#485](https://github.com/UiPath/coder_eval/pull/485),
  [`155ecb2`](https://github.com/UiPath/coder_eval/commit/155ecb2b61cfd609b5b5e6dc8470536860fc42b1))

- **antigravity**: Describe the PATH-mutation window as the full harness context-entry, not just the
  Popen ([#487](https://github.com/UiPath/coder_eval/pull/487),
  [`412d28f`](https://github.com/UiPath/coder_eval/commit/412d28fab21221ce1d3d272f392fc87eee93fc33))

- **tutorials**: Add a section about docker instalation
  ([#482](https://github.com/UiPath/coder_eval/pull/482),
  [`47b3e0b`](https://github.com/UiPath/coder_eval/commit/47b3e0bbbd9e2b05f340571869f1e4324d226424))

- **tutorials**: Changed some texts to make more clear
  ([#482](https://github.com/UiPath/coder_eval/pull/482),
  [`47b3e0b`](https://github.com/UiPath/coder_eval/commit/47b3e0bbbd9e2b05f340571869f1e4324d226424))

- **tutorials**: Fix links ([#482](https://github.com/UiPath/coder_eval/pull/482),
  [`47b3e0b`](https://github.com/UiPath/coder_eval/commit/47b3e0bbbd9e2b05f340571869f1e4324d226424))

- **tutorials**: Fix stale uipath-credentials claim + review nits
  ([#482](https://github.com/UiPath/coder_eval/pull/482),
  [`47b3e0b`](https://github.com/UiPath/coder_eval/commit/47b3e0bbbd9e2b05f340571869f1e4324d226424))

- **tutorials**: Rename docker tutorials ([#482](https://github.com/UiPath/coder_eval/pull/482),
  [`47b3e0b`](https://github.com/UiPath/coder_eval/commit/47b3e0bbbd9e2b05f340571869f1e4324d226424))

### Refactoring

- **antigravity**: Type the spawn-lock loop global as AbstractEventLoop | None instead of Any
  ([#487](https://github.com/UiPath/coder_eval/pull/487),
  [`412d28f`](https://github.com/UiPath/coder_eval/commit/412d28fab21221ce1d3d272f392fc87eee93fc33))

### Testing

- **antigravity**: Cover PATH restore when the spawn guard body raises
  ([#487](https://github.com/UiPath/coder_eval/pull/487),
  [`412d28f`](https://github.com/UiPath/coder_eval/commit/412d28fab21221ce1d3d272f392fc87eee93fc33))


## v0.8.1 (2026-07-06)

### Bug Fixes

- Address PR #468 review — OSS-prep docs/CI/packaging papercuts
  ([#468](https://github.com/UiPath/coder_eval/pull/468),
  [`7e75cd8`](https://github.com/UiPath/coder_eval/commit/7e75cd86712966b17a16035b5b0328d1388dbcb6))

- Code review fixes for open-source-docs-cleanup
  ([#481](https://github.com/UiPath/coder_eval/pull/481),
  [`1810741`](https://github.com/UiPath/coder_eval/commit/18107418f8c5d129b27834479f2e90218795cb85))

- Results of Fable code review: discriminated unions, judge retry/ERROR escalation, DEFAULT_*
  removal, resilience fixes ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **agents**: Address Antigravity review — loud turn-status conversion + test/lint hardening
  ([#461](https://github.com/UiPath/coder_eval/pull/461),
  [`74e4774`](https://github.com/UiPath/coder_eval/commit/74e4774c52a7e3b2d0e91413d03379ca6ff3b81b))

- **agents**: Let Antigravity read skill files inside workspace_only sandbox
  ([#461](https://github.com/UiPath/coder_eval/pull/461),
  [`74e4774`](https://github.com/UiPath/coder_eval/commit/74e4774c52a7e3b2d0e91413d03379ca6ff3b81b))

- **agents**: Normalize Antigravity tool-call params to canonical keys
  ([#461](https://github.com/UiPath/coder_eval/pull/461),
  [`74e4774`](https://github.com/UiPath/coder_eval/commit/74e4774c52a7e3b2d0e91413d03379ca6ff3b81b))

- **agents**: Silence pyright on optional google-antigravity import
  ([#461](https://github.com/UiPath/coder_eval/pull/461),
  [`74e4774`](https://github.com/UiPath/coder_eval/commit/74e4774c52a7e3b2d0e91413d03379ca6ff3b81b))

- **ci**: Close token-exfil + comment-injection gaps in claude-pr-review
  ([#472](https://github.com/UiPath/coder_eval/pull/472),
  [`9e374de`](https://github.com/UiPath/coder_eval/commit/9e374de64a89e9d8e4d87b3e25b2ab17b654d55a))

- **ci**: Harden claude-pr-review with tool + comment allowlists
  ([#472](https://github.com/UiPath/coder_eval/pull/472),
  [`9e374de`](https://github.com/UiPath/coder_eval/commit/9e374de64a89e9d8e4d87b3e25b2ab17b654d55a))

- **codex**: Apply env_path_prepend to app-server PATH so mock CLIs shadow real ones
  ([#480](https://github.com/UiPath/coder_eval/pull/480),
  [`8a53bbe`](https://github.com/UiPath/coder_eval/commit/8a53bbe024fb628d4fd16c88b4564d9c1ba09562))

- **docker**: Real multi-stage runtime kit + drop unused label (review)
  ([#466](https://github.com/UiPath/coder_eval/pull/466),
  [`15712a6`](https://github.com/UiPath/coder_eval/commit/15712a6c74cb3a12032e5ac9035dff1f0bcb552d))

- **errors**: 6/6 — categorization fall-through + sandbox-cleanup guard
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **evalboard**: Collapsed replicate row shows Passed if any replicate passed
  ([#474](https://github.com/UiPath/coder_eval/pull/474),
  [`caa9cee`](https://github.com/UiPath/coder_eval/commit/caa9ceeacc59b362b3e7b4dae995bf751d3cbcde))

- **evalboard**: Colour all failure statuses red, not grey
  ([#474](https://github.com/UiPath/coder_eval/pull/474),
  [`caa9cee`](https://github.com/UiPath/coder_eval/commit/caa9ceeacc59b362b3e7b4dae995bf751d3cbcde))

- **evalboard**: Reconcile window-summary Runs denominator and share passClass
  ([#477](https://github.com/UiPath/coder_eval/pull/477),
  [`936731b`](https://github.com/UiPath/coder_eval/commit/936731b2f799f450070fb7d935ebb2b0b3dcf93e))

### Chores

- **docs**: 1/3 — delete internal doc trees, CLA, and feature-doc process
  ([#481](https://github.com/UiPath/coder_eval/pull/481),
  [`1810741`](https://github.com/UiPath/coder_eval/commit/18107418f8c5d129b27834479f2e90218795cb85))

### Code Style

- **samples**: Restore upstream curly quotes in pddl prompt
  ([#473](https://github.com/UiPath/coder_eval/pull/473),
  [`6bc706f`](https://github.com/UiPath/coder_eval/commit/6bc706fd3249a16de20bbe52728c10d8ecd2b868))

### Documentation

- 2/3 — purge all dangling references to the deleted docs/features tree
  ([#481](https://github.com/UiPath/coder_eval/pull/481),
  [`1810741`](https://github.com/UiPath/coder_eval/commit/18107418f8c5d129b27834479f2e90218795cb85))

- Add Contributor License Agreement file and reference it in CONTRIBUTING
  ([#468](https://github.com/UiPath/coder_eval/pull/468),
  [`7e75cd8`](https://github.com/UiPath/coder_eval/commit/7e75cd86712966b17a16035b5b0328d1388dbcb6))

- Address PR #468 review round 2 — remove workflow residue from public tree
  ([#468](https://github.com/UiPath/coder_eval/pull/468),
  [`7e75cd8`](https://github.com/UiPath/coder_eval/commit/7e75cd86712966b17a16035b5b0328d1388dbcb6))

- Address PR #481 review — scrub residues, purge dangling refs
  ([#481](https://github.com/UiPath/coder_eval/pull/481),
  [`1810741`](https://github.com/UiPath/coder_eval/commit/18107418f8c5d129b27834479f2e90218795cb85))

- Defer type-Literal-default lint candidate from top5-review-fixes run
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- Open-source prep — community-health files, docs, and review fixes
  ([#468](https://github.com/UiPath/coder_eval/pull/468),
  [`7e75cd8`](https://github.com/UiPath/coder_eval/commit/7e75cd86712966b17a16035b5b0328d1388dbcb6))

- Open-source prep — delete internal doc trees, purge references, add tutorials 04/05
  ([#481](https://github.com/UiPath/coder_eval/pull/481),
  [`1810741`](https://github.com/UiPath/coder_eval/commit/18107418f8c5d129b27834479f2e90218795cb85))

- Sweep stale .env DEFAULT_* references after layer-5 removal
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **samples**: Add step-by-step run guide to SkillsBench README
  ([#473](https://github.com/UiPath/coder_eval/pull/473),
  [`6bc706f`](https://github.com/UiPath/coder_eval/commit/6bc706fd3249a16de20bbe52728c10d8ecd2b868))

- **tasks**: Lead the tasks README with samples, sentinels below
  ([#473](https://github.com/UiPath/coder_eval/pull/473),
  [`6bc706f`](https://github.com/UiPath/coder_eval/commit/6bc706fd3249a16de20bbe52728c10d8ecd2b868))

- **tutorials**: 3/3 — add 04 Writing a task and 05 Comparing two models
  ([#481](https://github.com/UiPath/coder_eval/pull/481),
  [`1810741`](https://github.com/UiPath/coder_eval/commit/18107418f8c5d129b27834479f2e90218795cb85))

### Features

- **agents**: Add Antigravity (Gemini) backend via google-antigravity SDK
  ([#461](https://github.com/UiPath/coder_eval/pull/461),
  [`74e4774`](https://github.com/UiPath/coder_eval/commit/74e4774c52a7e3b2d0e91413d03379ca6ff3b81b))

- **agents**: Wire Antigravity skill discovery via native skills_paths
  ([#461](https://github.com/UiPath/coder_eval/pull/461),
  [`74e4774`](https://github.com/UiPath/coder_eval/commit/74e4774c52a7e3b2d0e91413d03379ca6ff3b81b))

- **config**: 5/6 — remove the .env DEFAULT_* layer-5 knobs
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **docker**: Make docker-images — build agent + runtime kit in one command
  ([#466](https://github.com/UiPath/coder_eval/pull/466),
  [`15712a6`](https://github.com/UiPath/coder_eval/commit/15712a6c74cb3a12032e5ac9035dff1f0bcb552d))

- **docker**: Relocatable runtime kit for inject-mode tasks
  ([#466](https://github.com/UiPath/coder_eval/pull/466),
  [`15712a6`](https://github.com/UiPath/coder_eval/commit/15712a6c74cb3a12032e5ac9035dff1f0bcb552d))

- **evalboard**: K/N ✓ pass-count badge on replicated task rows
  ([#474](https://github.com/UiPath/coder_eval/pull/474),
  [`caa9cee`](https://github.com/UiPath/coder_eval/commit/caa9ceeacc59b362b3e7b4dae995bf751d3cbcde))

- **evalboard**: Per-task pass rate + k/N ✓ badge for replicated runs
  ([#474](https://github.com/UiPath/coder_eval/pull/474),
  [`caa9cee`](https://github.com/UiPath/coder_eval/commit/caa9ceeacc59b362b3e7b4dae995bf751d3cbcde))

- **evalboard**: Per-task pass rate across replicates
  ([#474](https://github.com/UiPath/coder_eval/pull/474),
  [`caa9cee`](https://github.com/UiPath/coder_eval/commit/caa9ceeacc59b362b3e7b4dae995bf751d3cbcde))

- **evalboard**: Window cost + run summary on the front page
  ([#477](https://github.com/UiPath/coder_eval/pull/477),
  [`936731b`](https://github.com/UiPath/coder_eval/commit/936731b2f799f450070fb7d935ebb2b0b3dcf93e))

- **evaluation**: 4/6 — Bedrock judge retry + JudgeInfrastructureError escalation
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **lint**: 2/6 — CE024 discriminated-union rule + TemplateSource wrap
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **models**: 1/6 — discriminated SuccessCriterion union + fail-loud validate_registry
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **models**: 3/6 — extra=forbid on mutation models + CE009 scope extension
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **samples**: Add vendored SkillsBench sample tasks
  ([#473](https://github.com/UiPath/coder_eval/pull/473),
  [`6bc706f`](https://github.com/UiPath/coder_eval/commit/6bc706fd3249a16de20bbe52728c10d8ecd2b868))

- **samples**: Swap pddl-tpp-planning for court-form-filling
  ([#473](https://github.com/UiPath/coder_eval/pull/473),
  [`6bc706f`](https://github.com/UiPath/coder_eval/commit/6bc706fd3249a16de20bbe52728c10d8ecd2b868))

### Refactoring

- **evalboard**: Address PR review — consistent replicate rollup
  ([#474](https://github.com/UiPath/coder_eval/pull/474),
  [`caa9cee`](https://github.com/UiPath/coder_eval/commit/caa9ceeacc59b362b3e7b4dae995bf751d3cbcde))

- **tasks**: Group agent feature-tests under tasks/agents/ + add index
  ([#473](https://github.com/UiPath/coder_eval/pull/473),
  [`6bc706f`](https://github.com/UiPath/coder_eval/commit/6bc706fd3249a16de20bbe52728c10d8ecd2b868))

### Testing

- **agents**: Drop redundant module import in Antigravity timeout test
  ([#461](https://github.com/UiPath/coder_eval/pull/461),
  [`74e4774`](https://github.com/UiPath/coder_eval/commit/74e4774c52a7e3b2d0e91413d03379ca6ff3b81b))

- **codex**: Cover env_path_prepend PATH shadowing in _build_codex_env and start()
  ([#480](https://github.com/UiPath/coder_eval/pull/480),
  [`8a53bbe`](https://github.com/UiPath/coder_eval/commit/8a53bbe024fb628d4fd16c88b4564d9c1ba09562))

- **config**: Isolate defaults test from ambient TELEMETRY_ENABLED
  ([#483](https://github.com/UiPath/coder_eval/pull/483),
  [`6d2564f`](https://github.com/UiPath/coder_eval/commit/6d2564ff5bbf255a3c8f4c533572dc3058b5cb9c))

- **docker**: Drift guards + harden runtime kit (review feedback)
  ([#466](https://github.com/UiPath/coder_eval/pull/466),
  [`15712a6`](https://github.com/UiPath/coder_eval/commit/15712a6c74cb3a12032e5ac9035dff1f0bcb552d))


## v0.8.0 (2026-07-01)

### Bug Fixes

- **ci**: Disable telemetry workflow-wide in pr-checks (baked-in default would emit)
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

- **codex**: Fall back to full-access sandbox under the docker driver
  ([#459](https://github.com/UiPath/coder_eval/pull/459),
  [`371ab28`](https://github.com/UiPath/coder_eval/commit/371ab285b3526e950a0d9792eacec14fae8535cd))

- **codex**: Run end-to-end under the docker driver
  ([#459](https://github.com/UiPath/coder_eval/pull/459),
  [`371ab28`](https://github.com/UiPath/coder_eval/commit/371ab285b3526e950a0d9792eacec14fae8535cd))

- **deps**: Bump python-socketio/engineio to clear pip-audit CVEs
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

- **docker**: Copy ~/.claude symlinks verbatim so a plugin-cache loop can't abort setup
  ([#460](https://github.com/UiPath/coder_eval/pull/460),
  [`b192ca2`](https://github.com/UiPath/coder_eval/commit/b192ca28ad6c618a6d28b1e10eadd6bca54430c8))

- **enums**: Make FinalStatus.category exhaustive (no silent "failed" fall-through)
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

- **evalboard**: Align run-view count + trends with replicate collapse
  ([#458](https://github.com/UiPath/coder_eval/pull/458),
  [`a9f93e5`](https://github.com/UiPath/coder_eval/commit/a9f93e51b7ff2b1c21f1a892c49337306ae8cade))

- **pricing**: Inline proxy-shim deprecation message to satisfy pyright
  ([#463](https://github.com/UiPath/coder_eval/pull/463),
  [`75a07f9`](https://github.com/UiPath/coder_eval/commit/75a07f903a212269e5a608ba74833f5ab05d5e0c))

- **pricing**: Keep coder_eval.proxy.pricing as a deprecated alias
  ([#463](https://github.com/UiPath/coder_eval/pull/463),
  [`75a07f9`](https://github.com/UiPath/coder_eval/commit/75a07f903a212269e5a608ba74833f5ab05d5e0c))

- **sandbox**: Root Windows tempdir sandboxes off the user temp tree
  ([#465](https://github.com/UiPath/coder_eval/pull/465),
  [`f857c64`](https://github.com/UiPath/coder_eval/commit/f857c64d27ec861d6dafccc33406cac87fed2130))

- **telemetry**: First-run disclosure notice, README, caller-settable Source, SchemaVersion
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

- **telemetry**: Keep docker container silent to avoid double-counted Task.End
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

- **telemetry**: Never emit real telemetry from the test suite
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

- **telemetry**: One CoderEval.Task.End event per task + Category dim (drop divergent buckets)
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

- **telemetry**: Single Task.End event + Category dim, test isolation, exhaustiveness, baked-in
  default connection string ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

### Build System

- **docker**: Bake the codex agent into the default image
  ([#459](https://github.com/UiPath/coder_eval/pull/459),
  [`371ab28`](https://github.com/UiPath/coder_eval/commit/371ab285b3526e950a0d9792eacec14fae8535cd))

### Chores

- Bump socketio/engineio (CVE fixes) + address review feedback
  ([#462](https://github.com/UiPath/coder_eval/pull/462),
  [`80991c8`](https://github.com/UiPath/coder_eval/commit/80991c832dea9863e7845387b76a7cd6b2e2aeb6))

- Delete coder_eval.proxy.pricing shim + finish gateway-identifier cleanup
  ([#467](https://github.com/UiPath/coder_eval/pull/467),
  [`32e4e63`](https://github.com/UiPath/coder_eval/commit/32e4e638b4cffd5dc412fb7c73483b9096db29dc))

- Finish LLMGW residual cleanup left by the proxy removal
  ([#467](https://github.com/UiPath/coder_eval/pull/467),
  [`32e4e63`](https://github.com/UiPath/coder_eval/commit/32e4e638b4cffd5dc412fb7c73483b9096db29dc))

- Finish LLMGW residual cleanup left by the proxy removal (#463)
  ([#467](https://github.com/UiPath/coder_eval/pull/467),
  [`32e4e63`](https://github.com/UiPath/coder_eval/commit/32e4e638b4cffd5dc412fb7c73483b9096db29dc))

### Code Style

- Fix ruff E501 and invalid noqa warning ([#465](https://github.com/UiPath/coder_eval/pull/465),
  [`f857c64`](https://github.com/UiPath/coder_eval/commit/f857c64d27ec861d6dafccc33406cac87fed2130))

- **sandbox**: Wrap long mkdtemp dir= line to satisfy formatter
  ([#465](https://github.com/UiPath/coder_eval/pull/465),
  [`f857c64`](https://github.com/UiPath/coder_eval/commit/f857c64d27ec861d6dafccc33406cac87fed2130))

### Documentation

- Keep proxy design docs as historical records
  ([#463](https://github.com/UiPath/coder_eval/pull/463),
  [`75a07f9`](https://github.com/UiPath/coder_eval/commit/75a07f903a212269e5a608ba74833f5ab05d5e0c))

- **telemetry**: Drop remaining stale Task.End/.Failed references
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

### Features

- BUILD_FAILED status + capture build log for failed image builds
  ([#462](https://github.com/UiPath/coder_eval/pull/462),
  [`80991c8`](https://github.com/UiPath/coder_eval/commit/80991c832dea9863e7845387b76a7cd6b2e2aeb6))

- **evalboard**: Per-replicate task detail with a sticky run selector
  ([#458](https://github.com/UiPath/coder_eval/pull/458),
  [`a9f93e5`](https://github.com/UiPath/coder_eval/commit/a9f93e51b7ff2b1c21f1a892c49337306ae8cade))

- **telemetry**: Bake in a default App Insights connection string (env overrides)
  ([#456](https://github.com/UiPath/coder_eval/pull/456),
  [`fe27c5f`](https://github.com/UiPath/coder_eval/commit/fe27c5fb3d198b2e626a54d8d6b330cc248cc170))

### Refactoring

- Remove the LLM Gateway proxy backend and command
  ([#463](https://github.com/UiPath/coder_eval/pull/463),
  [`75a07f9`](https://github.com/UiPath/coder_eval/commit/75a07f903a212269e5a608ba74833f5ab05d5e0c))


## v0.7.2 (2026-06-25)

### Bug Fixes

- Address PR #450 review — CE020→CE021 rename, else-clause guard, round-trip + ctor-leak tests
  ([#450](https://github.com/UiPath/coder_eval/pull/450),
  [`faa91bd`](https://github.com/UiPath/coder_eval/commit/faa91bd579755c5593fac5e869f3846a28395cf8))

- Address PR #451 review findings (CodeQL + type/diagnostic nits)
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- Address PR #451 round-2 review findings (CodeQL + Docker test gap)
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- Code review fixes for decouple-base-agent-config-sdk-types
  ([#452](https://github.com/UiPath/coder_eval/pull/452),
  [`6283346`](https://github.com/UiPath/coder_eval/commit/62833466abef4852ebce6de8259b93f44ddd73c4))

- Code review fixes for malformed-task-json/sim-leak plan
  ([#450](https://github.com/UiPath/coder_eval/pull/450),
  [`faa91bd`](https://github.com/UiPath/coder_eval/commit/faa91bd579755c5593fac5e869f3846a28395cf8))

- Degrade-not-crash on malformed task.json + simulator scratch-dir leak
  ([#450](https://github.com/UiPath/coder_eval/pull/450),
  [`faa91bd`](https://github.com/UiPath/coder_eval/commit/faa91bd579755c5593fac5e869f3846a28395cf8))

- Full code review fixes for harness-lint-improvements
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- Harden CE019 scoping per final code review ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- High-priority code-review fixes (review 260622-1009)
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- PR-gate + review fixes (merge main, finalize hardening)
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **cli**: Drop codex+backend rejection — --backend routes the judges too
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **docker**: 1/3 — degrade-not-crash on malformed task.json
  ([#450](https://github.com/UiPath/coder_eval/pull/450),
  [`faa91bd`](https://github.com/UiPath/coder_eval/commit/faa91bd579755c5593fac5e869f3846a28395cf8))

- **evalboard**: Don't let mature-source scan crash the run page
  ([#455](https://github.com/UiPath/coder_eval/pull/455),
  [`b5d838d`](https://github.com/UiPath/coder_eval/commit/b5d838d679dc83a739933d7d0c96d042289c5996))

- **lint**: Full review fix — CE018 also flags list/set membership denylists
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **models**: Correct misleading type:none validation suggestion
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **orchestrator**: Code review fixes for phase 1
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **reports**: Avoid implicit string concat in denominator render line
  ([#453](https://github.com/UiPath/coder_eval/pull/453),
  [`c2412a7`](https://github.com/UiPath/coder_eval/commit/c2412a78281ed3c543074e278d7baa8a3ce93380))

- **reports**: Re-evaluate thresholds on missing-aggregator path so completion_rate is consistent
  ([#453](https://github.com/UiPath/coder_eval/pull/453),
  [`c2412a7`](https://github.com/UiPath/coder_eval/commit/c2412a78281ed3c543074e278d7baa8a3ce93380))

- **reports-html**: Phase 3 — _status_badge dispatches on FinalStatus.category
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **results**: Phase 1 — calculate_weighted_score fails loud on length mismatch
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **sampling**: Keep --sample-per-stratum nondeterministic by default
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **scoring**: Phase 7 — fail-loud weighted score + single-sourced all_criteria_passed gate
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **simulation**: 2/3 — self-cleaning UserSimulator.start() (no scratch leak)
  ([#450](https://github.com/UiPath/coder_eval/pull/450),
  [`faa91bd`](https://github.com/UiPath/coder_eval/commit/faa91bd579755c5593fac5e869f3846a28395cf8))

- **task-loader**: Phase 2 — CLI --sample-per-stratum reproducible-by-default
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **telemetry**: Code review fixes for phase 1
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

- **telemetry**: Code review fixes for phase 4
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

- **telemetry**: Full code review fixes — docker per-task events
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

- **telemetry**: Review fixes + reshape to generic product telemetry
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

- **tests**: Reset deadline-break scenario state between replays
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **types**: Phase 1 — promote pyright string-concat + missing-type-arg to error
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

### Chores

- Harness & lint improvements (code-review 2026-06-22)
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- Remove suite-aggregate-error-row-denominator scratch docs from repo root
  ([#453](https://github.com/UiPath/coder_eval/pull/453),
  [`c2412a7`](https://github.com/UiPath/coder_eval/commit/c2412a78281ed3c543074e278d7baa8a3ce93380))

- **claude**: Shared axis catalog, cr-workflow scoring fix + 3-way change class
  ([#445](https://github.com/UiPath/coder_eval/pull/445),
  [`21b7386`](https://github.com/UiPath/coder_eval/commit/21b7386a74938d6ca51087caec218f7791313dba))

- **evalboard**: Gitignore the coverage/ output dir
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **evalboard**: Remove deploy plumbing (moving to coder_eval_uipath)
  ([#447](https://github.com/UiPath/coder_eval/pull/447),
  [`50f570a`](https://github.com/UiPath/coder_eval/commit/50f570a11e6d22dc43e3925516cf55f99a18c662))

- **lint**: Phase 5 — enable PLR0915/PLR0912 ceiling with tracked debt markers
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **lint**: Renumber dialog-loop statement-cap rule CE019 -> CE020
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

### Code Style

- **test**: Drop extra blank line left by finalize-test removal
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

### Continuous Integration

- **claude-review**: Drop dead cross-repo skills-YAML check from prompt
  ([#444](https://github.com/UiPath/coder_eval/pull/444),
  [`6c4bc35`](https://github.com/UiPath/coder_eval/commit/6c4bc351b9f1edf419b8bb53567edb2a526e19dd))

- **claude-review**: Harden PR-review workflow for public open-sourcing
  ([#444](https://github.com/UiPath/coder_eval/pull/444),
  [`6c4bc35`](https://github.com/UiPath/coder_eval/commit/6c4bc351b9f1edf419b8bb53567edb2a526e19dd))

- **claude-review**: Harden PR-review workflow for public repo
  ([#444](https://github.com/UiPath/coder_eval/pull/444),
  [`6c4bc35`](https://github.com/UiPath/coder_eval/commit/6c4bc351b9f1edf419b8bb53567edb2a526e19dd))

### Documentation

- Mark suite-aggregate-error-row-denominator plan complete
  ([#453](https://github.com/UiPath/coder_eval/pull/453),
  [`c2412a7`](https://github.com/UiPath/coder_eval/commit/c2412a78281ed3c543074e278d7baa8a3ce93380))

- **evalboard**: Make public README local-only, drop deploy/Azure details
  ([#447](https://github.com/UiPath/coder_eval/pull/447),
  [`50f570a`](https://github.com/UiPath/coder_eval/commit/50f570a11e6d22dc43e3925516cf55f99a18c662))

- **evalboard**: Repoint README deploy section after plumbing move
  ([#447](https://github.com/UiPath/coder_eval/pull/447),
  [`50f570a`](https://github.com/UiPath/coder_eval/commit/50f570a11e6d22dc43e3925516cf55f99a18c662))

- **orchestrator**: Full code review fix — clarify finalize score-wrap asymmetry
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

### Features

- **cli**: Phase 12 — reject codex+bedrock/proxy, document sampling reproducibility
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **cli**: Phase 6 — constrain proxy --vendor with click.Choice
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **docker**: Mount a lean RW copy of ~/.claude instead of host dir read-only
  ([#446](https://github.com/UiPath/coder_eval/pull/446),
  [`dfcbf5b`](https://github.com/UiPath/coder_eval/commit/dfcbf5b0e12652e7a536d3d328fee61ddf8494bb))

- **evalboard**: Add EVALBOARD_EDITION edition flag
  ([#447](https://github.com/UiPath/coder_eval/pull/447),
  [`50f570a`](https://github.com/UiPath/coder_eval/commit/50f570a11e6d22dc43e3925516cf55f99a18c662))

- **evalboard**: Add OSS edition and move deploy plumbing to coder_eval_uipath
  ([#447](https://github.com/UiPath/coder_eval/pull/447),
  [`50f570a`](https://github.com/UiPath/coder_eval/commit/50f570a11e6d22dc43e3925516cf55f99a18c662))

- **evalboard**: Clickable mature test links + trends maturity
  ([#455](https://github.com/UiPath/coder_eval/pull/455),
  [`b5d838d`](https://github.com/UiPath/coder_eval/commit/b5d838d679dc83a739933d7d0c96d042289c5996))

- **evalboard**: Gate more internal-only surfaces in OSS edition
  ([#447](https://github.com/UiPath/coder_eval/pull/447),
  [`50f570a`](https://github.com/UiPath/coder_eval/commit/50f570a11e6d22dc43e3925516cf55f99a18c662))

- **evalboard**: Hide internal-only nav links in OSS edition
  ([#447](https://github.com/UiPath/coder_eval/pull/447),
  [`50f570a`](https://github.com/UiPath/coder_eval/commit/50f570a11e6d22dc43e3925516cf55f99a18c662))

- **evalboard**: Mature-link popover + simpler trends maturity
  ([#455](https://github.com/UiPath/coder_eval/pull/455),
  [`b5d838d`](https://github.com/UiPath/coder_eval/commit/b5d838d679dc83a739933d7d0c96d042289c5996))

- **lint**: Phase 3 — CE018 no-final-status-name-denylist + dispatch _status_badge on category
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **reports**: 1/2 — record ERROR-row exclusion + gateable completion_rate in suite aggregates
  ([#453](https://github.com/UiPath/coder_eval/pull/453),
  [`c2412a7`](https://github.com/UiPath/coder_eval/commit/c2412a78281ed3c543074e278d7baa8a3ce93380))

- **reports**: Record ERROR-row exclusion & expose gateable completion_rate in suite aggregates
  ([#453](https://github.com/UiPath/coder_eval/pull/453),
  [`c2412a7`](https://github.com/UiPath/coder_eval/commit/c2412a78281ed3c543074e278d7baa8a3ce93380))

- **telemetry**: Opt-out usage telemetry via OpenTelemetry → Azure App Insights customEvents
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

- **telemetry**: Phase 1 — telemetry module + config + core deps
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

- **telemetry**: Phase 2 — emit run-start + task-end/failed events
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

- **telemetry**: Phase 3 — per-command CoderEval.Cli.<name> events
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

- **telemetry**: Phase 4 — CE018 lint rule + feature doc
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))

### Refactoring

- Decompose agent turn-loops + the five remaining god-functions
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **agents**: Phase 4 — shared finalize/raise/partial-record kernels on Agent
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **claude-agent**: Phase 2 — extract _ClaudeTurnState + _build_claude_query
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **cli**: Phase 9 — extract pure heartbeat_is_fresh watchdog predicate
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **codex-agent**: Drop dead prev_prompt_tokens + fix post-watchdog timeout state
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **codex-agent**: Phase 3 — extract _CodexTurnState
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **docker**: 4/5 — decompose DockerRunner.run into staged helpers
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **errors**: 1/5 — decompose categorize_error into group classifiers
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **errors**: Phase 8 — delete dead ErrorCategory members + add liveness contract test
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **models**: 1/2 — decouple BaseAgentConfig from claude-code-sdk types
  ([#452](https://github.com/UiPath/coder_eval/pull/452),
  [`6283346`](https://github.com/UiPath/coder_eval/commit/62833466abef4852ebce6de8259b93f44ddd73c4))

- **models**: Decouple BaseAgentConfig from claude-code-sdk types (+ CE020 guard)
  ([#452](https://github.com/UiPath/coder_eval/pull/452),
  [`6283346`](https://github.com/UiPath/coder_eval/commit/62833466abef4852ebce6de8259b93f44ddd73c4))

- **models**: Phase 4 — declare type on BaseSuccessCriterion, drop getattr type-holes
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **orchestrator**: 5/5 — decompose _simulation_dialog_loop + add CE019 ratchet
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **orchestrator**: Phase 2 — drop run_batch wrapper, promote reportImportCycles to error
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **orchestrator**: Phase 6 — DRY simulation telemetry via one builder
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **reports**: 2/5 — decompose generate_markdown into section helpers
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **reports**: 3/5 — decompose generate_experiment_report into section helpers
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

### Testing

- Address review — guard SettingSource mirror + freeze codex task.json shape
  ([#452](https://github.com/UiPath/coder_eval/pull/452),
  [`6283346`](https://github.com/UiPath/coder_eval/commit/62833466abef4852ebce6de8259b93f44ddd73c4))

- Move setting_sources merge-strategy assertion to Claude subclass
  ([#452](https://github.com/UiPath/coder_eval/pull/452),
  [`6283346`](https://github.com/UiPath/coder_eval/commit/62833466abef4852ebce6de8259b93f44ddd73c4))

- Resolve CodeQL mixed-import alert on agent_config
  ([#452](https://github.com/UiPath/coder_eval/pull/452),
  [`6283346`](https://github.com/UiPath/coder_eval/commit/62833466abef4852ebce6de8259b93f44ddd73c4))

- Stop codex CLI test leaking settings.api_backend into later tests
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **agents**: Phase 1 review fix — keep Claude goldens collectable without codex
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **agents**: Phase 1 — golden-master characterization harness
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **agents**: Phase 4 review fix — lock _state-before-finalize ordering
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **cli**: Code review fixes for phase 4 ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **cli**: Phase 11 — CliRunner coverage for the report command
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **cli**: Phase 4 — report CLI tests + extract heartbeat_is_alive helper
  ([#439](https://github.com/UiPath/coder_eval/pull/439),
  [`3e2d668`](https://github.com/UiPath/coder_eval/commit/3e2d668fc2f8c5df79d301568873ba745981b167))

- **codex**: Split SDK-independent unit tests into an ungated file
  ([#451](https://github.com/UiPath/coder_eval/pull/451),
  [`5c285d6`](https://github.com/UiPath/coder_eval/commit/5c285d6a5749af4bc0038cfafc7bdb0bd0f1b090))

- **evalboard**: Cover EVALBOARD_EDITION gate
  ([#447](https://github.com/UiPath/coder_eval/pull/447),
  [`50f570a`](https://github.com/UiPath/coder_eval/commit/50f570a11e6d22dc43e3925516cf55f99a18c662))

- **lint**: 2/2 — add CE020 banning SDK-typed BaseAgentConfig fields
  ([#452](https://github.com/UiPath/coder_eval/pull/452),
  [`6283346`](https://github.com/UiPath/coder_eval/commit/62833466abef4852ebce6de8259b93f44ddd73c4))

- **lint**: 3/3 — add CE020 guarding EvaluationResult.model_validate_json
  ([#450](https://github.com/UiPath/coder_eval/pull/450),
  [`faa91bd`](https://github.com/UiPath/coder_eval/commit/faa91bd579755c5593fac5e869f3846a28395cf8))

- **lint**: Code review fix for phase 3 — pin CE018 denylist to FinalStatus
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **models**: Code review fix for phase 4 — accurate union test name + bogus-tag assertion
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **proxy**: Phase 10 — TokenManager._acquire_token HTTP unit test via httpx.MockTransport
  ([#440](https://github.com/UiPath/coder_eval/pull/440),
  [`6dd7fae`](https://github.com/UiPath/coder_eval/commit/6dd7fae93880faee02d447eef7275d6f2feec44e))

- **reports**: 2/2 — ERROR-row denominator + completion_rate gate tests
  ([#453](https://github.com/UiPath/coder_eval/pull/453),
  [`c2412a7`](https://github.com/UiPath/coder_eval/commit/c2412a78281ed3c543074e278d7baa8a3ce93380))

- **telemetry**: Strip ANSI before asserting on --help output
  ([#441](https://github.com/UiPath/coder_eval/pull/441),
  [`2f84789`](https://github.com/UiPath/coder_eval/commit/2f847893c87b283b2720b7b2de60e5deb08433d0))


## v0.7.1 (2026-06-22)

### Bug Fixes

- **cli**: Harden aggregate recovery path and disclose rebuild scope
  ([#438](https://github.com/UiPath/coder_eval/pull/438),
  [`5f32a13`](https://github.com/UiPath/coder_eval/commit/5f32a13003b51cdeb5be68c48ffcd5931d73a3be))

- **deps**: Bump pydantic-settings and msgpack to patch CVEs
  ([#435](https://github.com/UiPath/coder_eval/pull/435),
  [`24a0e06`](https://github.com/UiPath/coder_eval/commit/24a0e06d7d78334b062cbb47dbf51a8d7a68c6d7))

- **evalboard**: Date and sort ad-hoc runs by run start_time
  ([#432](https://github.com/UiPath/coder_eval/pull/432),
  [`f058ea8`](https://github.com/UiPath/coder_eval/commit/f058ea8a4c5e6276c8391229bcf585d084861c17))

- **evalboard**: Exclude mature-skipped tasks from run-page cost/duration metrics
  ([#427](https://github.com/UiPath/coder_eval/pull/427),
  [`18f303c`](https://github.com/UiPath/coder_eval/commit/18f303c2e67008000a7d3d91ebf39f477b67f419))

### Build System

- Sync uv.lock after dropping pylint/radon scoring deps
  ([#430](https://github.com/UiPath/coder_eval/pull/430),
  [`1abf449`](https://github.com/UiPath/coder_eval/commit/1abf449359c7b9fb03e0c12bf03f77107fdc2b50))

### Chores

- Relicense from MIT to Apache 2.0 with UiPath copyright notice
  ([#435](https://github.com/UiPath/coder_eval/pull/435),
  [`24a0e06`](https://github.com/UiPath/coder_eval/commit/24a0e06d7d78334b062cbb47dbf51a8d7a68c6d7))

### Features

- Restore HTML report generation and the report command
  ([#430](https://github.com/UiPath/coder_eval/pull/430),
  [`1abf449`](https://github.com/UiPath/coder_eval/commit/1abf449359c7b9fb03e0c12bf03f77107fdc2b50))

- **cli**: Add aggregate to rebuild run.json/run.md from task.json
  ([#438](https://github.com/UiPath/coder_eval/pull/438),
  [`5f32a13`](https://github.com/UiPath/coder_eval/commit/5f32a13003b51cdeb5be68c48ffcd5931d73a3be))

- **cli**: Add summarize to rebuild run.json/run.md from task.json
  ([#438](https://github.com/UiPath/coder_eval/pull/438),
  [`5f32a13`](https://github.com/UiPath/coder_eval/commit/5f32a13003b51cdeb5be68c48ffcd5931d73a3be))

- **evalboard**: Cap ad-hoc runs with a show-all toggle
  ([#432](https://github.com/UiPath/coder_eval/pull/432),
  [`f058ea8`](https://github.com/UiPath/coder_eval/commit/f058ea8a4c5e6276c8391229bcf585d084861c17))

- **evalboard**: Date, sort, and paginate the ad-hoc runs section
  ([#432](https://github.com/UiPath/coder_eval/pull/432),
  [`f058ea8`](https://github.com/UiPath/coder_eval/commit/f058ea8a4c5e6276c8391229bcf585d084861c17))

- **evalboard**: Mark skipped-mature tasks with a non-clickable badge
  ([#427](https://github.com/UiPath/coder_eval/pull/427),
  [`18f303c`](https://github.com/UiPath/coder_eval/commit/18f303c2e67008000a7d3d91ebf39f477b67f419))

- **evalboard**: Show mature tasks as green passes, keep trend averages honest
  ([#427](https://github.com/UiPath/coder_eval/pull/427),
  [`18f303c`](https://github.com/UiPath/coder_eval/commit/18f303c2e67008000a7d3d91ebf39f477b67f419))

### Refactoring

- Remove dormant features ahead of open-sourcing
  ([#430](https://github.com/UiPath/coder_eval/pull/430),
  [`1abf449`](https://github.com/UiPath/coder_eval/commit/1abf449359c7b9fb03e0c12bf03f77107fdc2b50))

- Remove dormant features ahead of open-sourcing (#422)
  ([#430](https://github.com/UiPath/coder_eval/pull/430),
  [`1abf449`](https://github.com/UiPath/coder_eval/commit/1abf449359c7b9fb03e0c12bf03f77107fdc2b50))

- Scrub stale references to removed features ([#430](https://github.com/UiPath/coder_eval/pull/430),
  [`1abf449`](https://github.com/UiPath/coder_eval/commit/1abf449359c7b9fb03e0c12bf03f77107fdc2b50))

- **cli**: Rename summarize command to aggregate
  ([#438](https://github.com/UiPath/coder_eval/pull/438),
  [`5f32a13`](https://github.com/UiPath/coder_eval/commit/5f32a13003b51cdeb5be68c48ffcd5931d73a3be))

### Testing

- Isolate version-info tests from the host UiPath CLI
  ([#430](https://github.com/UiPath/coder_eval/pull/430),
  [`1abf449`](https://github.com/UiPath/coder_eval/commit/1abf449359c7b9fb03e0c12bf03f77107fdc2b50))


## v0.7.0 (2026-06-16)

### Bug Fixes

- Address pr:424 review nits (pricing seam + error-category contract)
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

- Code review findings for pricing seam + error category
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

- Full code review fixes for delegate-sdk base primitives (phases 1-3)
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

- **errors**: Code review fixes for phase 1 ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

### Documentation

- Correct the is-not-None lookup rationale (review follow-up)
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

- Surface register_pricing extension point + BYOA worked example
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

- **pricing**: Add feature spec for the pricing registration seam
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

### Features

- Delegate-sdk base primitives — AgentConfigError + pricing registration seam
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

- **errors**: Add generic AgentConfigError + AGENT_CONFIG_ERROR category
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))

- **pricing**: Add register_pricing seam for plugin-contributed model rates
  ([#424](https://github.com/UiPath/coder_eval/pull/424),
  [`b24010e`](https://github.com/UiPath/coder_eval/commit/b24010e28f6768a62ba456de4e473ca04a3e9a85))


## v0.6.2 (2026-06-16)

### Build System

- **deps**: Bump aiohttp, cryptography, python-multipart, starlette for CVEs
  ([#426](https://github.com/UiPath/coder_eval/pull/426),
  [`633628c`](https://github.com/UiPath/coder_eval/commit/633628c1fc6d0fb96987aa317c87f7b36c817ab3))

### Continuous Integration

- **release**: Drop dry-run input; dispatch always cuts a release
  ([#426](https://github.com/UiPath/coder_eval/pull/426),
  [`633628c`](https://github.com/UiPath/coder_eval/commit/633628c1fc6d0fb96987aa317c87f7b36c817ab3))

- **release**: Make releases manual via dispatch with dry-run preview
  ([#426](https://github.com/UiPath/coder_eval/pull/426),
  [`633628c`](https://github.com/UiPath/coder_eval/commit/633628c1fc6d0fb96987aa317c87f7b36c817ab3))

- **release**: Manual dispatch-triggered release + versioned agent image
  ([#426](https://github.com/UiPath/coder_eval/pull/426),
  [`633628c`](https://github.com/UiPath/coder_eval/commit/633628c1fc6d0fb96987aa317c87f7b36c817ab3))

- **release**: Pick bump level at dispatch, not from commit messages
  ([#426](https://github.com/UiPath/coder_eval/pull/426),
  [`633628c`](https://github.com/UiPath/coder_eval/commit/633628c1fc6d0fb96987aa317c87f7b36c817ab3))

- **release**: Publish versioned agent image from the release job
  ([#426](https://github.com/UiPath/coder_eval/pull/426),
  [`633628c`](https://github.com/UiPath/coder_eval/commit/633628c1fc6d0fb96987aa317c87f7b36c817ab3))


## v0.6.1 (2026-06-15)

### Bug Fixes

- **docker**: Pin Claude Code CLI version (was @latest)
  ([#425](https://github.com/UiPath/coder_eval/pull/425),
  [`ae47e87`](https://github.com/UiPath/coder_eval/commit/ae47e875274b428825b9482365df2745e132fe70))

### Continuous Integration

- Remove validate-skills-yamls job from PR checks
  ([#413](https://github.com/UiPath/coder_eval/pull/413),
  [`c205207`](https://github.com/UiPath/coder_eval/commit/c2052072fc0421b852046723749b74f6d1002fcf))

### Documentation

- **docker**: Trim historical narrative from Claude Code pin comment
  ([#425](https://github.com/UiPath/coder_eval/pull/425),
  [`ae47e87`](https://github.com/UiPath/coder_eval/commit/ae47e875274b428825b9482365df2745e132fe70))


## v0.6.0 (2026-06-15)

### Chores

- Drop leftover eval-runner config refs from coder_eval
  ([#419](https://github.com/UiPath/coder_eval/pull/419),
  [`b862794`](https://github.com/UiPath/coder_eval/commit/b8627940ee940cbddd6ccf1c5a8c9c831f7af79b))

### Continuous Integration

- Drop UiPath/skills cross-repo checks ([#419](https://github.com/UiPath/coder_eval/pull/419),
  [`b862794`](https://github.com/UiPath/coder_eval/commit/b8627940ee940cbddd6ccf1c5a8c9c831f7af79b))

### Features

- **review**: Add workflow-orchestrated code-review skill + harden the full review command
  ([#423](https://github.com/UiPath/coder_eval/pull/423),
  [`ac7b2e0`](https://github.com/UiPath/coder_eval/commit/ac7b2e01b25ca9ee5133aaf492af1358309e3587))

### Refactoring

- Move dashboard CI to coder_eval_uipath (as eval-runner)
  ([#419](https://github.com/UiPath/coder_eval/pull/419),
  [`b862794`](https://github.com/UiPath/coder_eval/commit/b8627940ee940cbddd6ccf1c5a8c9c831f7af79b))

- Remove dashboard CI (moved to coder_eval_uipath as eval-runner)
  ([#419](https://github.com/UiPath/coder_eval/pull/419),
  [`b862794`](https://github.com/UiPath/coder_eval/commit/b8627940ee940cbddd6ccf1c5a8c9c831f7af79b))


## v0.5.0 (2026-06-12)

### Bug Fixes

- **agents**: Address PR #416 review feedback
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Break plugins<->registry import cycle (CodeQL)
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Code review fixes for phase 1 ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Code review fixes for phase 2 — uniform ResolvedAgentConfig
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Code review fixes for phase 3 ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Full code review fixes for BYOA SPI
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Guard duplicate plugin-kind registration + review polish
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **ci**: Byoa fixture plugin uses hatchling only-include, not setuptools py-modules
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

### Features

- **agents**: Bring-your-own-agent (BYOA) plugin SPI
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Phase 1 — entry-point plugin discovery + string-keyed registry
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Phase 2 — registry-driven agent config dispatch
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))

- **agents**: Phase 3 — worked BYOA plugin, live test + CI, docs
  ([#416](https://github.com/UiPath/coder_eval/pull/416),
  [`df9ac29`](https://github.com/UiPath/coder_eval/commit/df9ac2909760d1083fc42760fa2bf1ddf941e6f1))


## v0.4.0 (2026-06-12)

### Bug Fixes

- **docker**: Pin framework entrypoint via docker run --entrypoint
  ([#418](https://github.com/UiPath/coder_eval/pull/418),
  [`a86ad2b`](https://github.com/UiPath/coder_eval/commit/a86ad2b192856d97d58c288992c86556bbce8bfd))

- **docker**: Restore actionable runtime-image guard; reconcile docs
  ([#418](https://github.com/UiPath/coder_eval/pull/418),
  [`a86ad2b`](https://github.com/UiPath/coder_eval/commit/a86ad2b192856d97d58c288992c86556bbce8bfd))

### Features

- **docker**: Pin framework entrypoint via `docker run --entrypoint`
  ([#418](https://github.com/UiPath/coder_eval/pull/418),
  [`a86ad2b`](https://github.com/UiPath/coder_eval/commit/a86ad2b192856d97d58c288992c86556bbce8bfd))

### Refactoring

- **docker**: Coder-eval-specific entrypoint, drop baked ENTRYPOINT
  ([#418](https://github.com/UiPath/coder_eval/pull/418),
  [`a86ad2b`](https://github.com/UiPath/coder_eval/commit/a86ad2b192856d97d58c288992c86556bbce8bfd))


## v0.3.0 (2026-06-12)

### Chores

- Update uv.lock ([#415](https://github.com/UiPath/coder_eval/pull/415),
  [`fdce101`](https://github.com/UiPath/coder_eval/commit/fdce101a750aafa629b43233ec6b0e70c367e6cc))

### Continuous Integration

- Add --strict so no-op release exits non-zero
  ([#417](https://github.com/UiPath/coder_eval/pull/417),
  [`4f6876b`](https://github.com/UiPath/coder_eval/commit/4f6876b12199e70bd5a30d4dbd3cce0a9eff9ced))

- Add conventional commits checker for PR titles and commits
  ([#406](https://github.com/UiPath/coder_eval/pull/406),
  [`ff73e9a`](https://github.com/UiPath/coder_eval/commit/ff73e9aee0e4fce602471b3cedae6ab07b3a2fae))

- Configure git identity before amending release commit
  ([#420](https://github.com/UiPath/coder_eval/pull/420),
  [`37923e8`](https://github.com/UiPath/coder_eval/commit/37923e8a47f2f6f8248812fca54c5c8dc83c6899))

- Fix false-positive release on non-releasable commits
  ([#417](https://github.com/UiPath/coder_eval/pull/417),
  [`4f6876b`](https://github.com/UiPath/coder_eval/commit/4f6876b12199e70bd5a30d4dbd3cce0a9eff9ced))

- Fix orphaned tag after uv.lock amend ([#415](https://github.com/UiPath/coder_eval/pull/415),
  [`fdce101`](https://github.com/UiPath/coder_eval/commit/fdce101a750aafa629b43233ec6b0e70c367e6cc))

- Regenerate uv.lock in the release commit ([#415](https://github.com/UiPath/coder_eval/pull/415),
  [`fdce101`](https://github.com/UiPath/coder_eval/commit/fdce101a750aafa629b43233ec6b0e70c367e6cc))

### Features

- Skill-activation nightly — stratified sampling, per-skill recall, evalboard view
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **activation**: Compute activation score + add Slack line
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **activation**: Enrich case rows + rework the evalboard activation views
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **activation**: Keep activation rows out of run-level metrics
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **activation**: Merge skills + activation into one nightly run
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **activation**: Per-skill recall aggregation + evalboard view
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **activation**: Run 20/skill nightly via --sample-per-stratum
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **activation**: Run as a nested sub-run instead of merging into run.json
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **activation**: Surface activation in the evalboard (front page, run card, dedicated page)
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **dataset**: Stratified random sampling; make --sample random
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))

- **evalboard**: Hide activation rows from run view by default
  ([#391](https://github.com/UiPath/coder_eval/pull/391),
  [`ecc0403`](https://github.com/UiPath/coder_eval/commit/ecc04032a20e8350bcabca67fccdc6c3118b494b))


## v0.2.1 (2026-06-11)

### Bug Fixes

- Pin BYOD smoke template to coder-eval-agent:latest
  ([#401](https://github.com/UiPath/coder_eval/pull/401),
  [`6405391`](https://github.com/UiPath/coder_eval/commit/64053914411ae3b82e888de3b44246a6ea2155b6))

- Sync uv.lock with the 0.2.0 version bump ([#401](https://github.com/UiPath/coder_eval/pull/401),
  [`6405391`](https://github.com/UiPath/coder_eval/commit/64053914411ae3b82e888de3b44246a6ea2155b6))

### Refactoring

- Remove UiPath eval content moved to coder-eval-uipath
  ([#401](https://github.com/UiPath/coder_eval/pull/401),
  [`6405391`](https://github.com/UiPath/coder_eval/commit/64053914411ae3b82e888de3b44246a6ea2155b6))

- Sweep remaining references to moved eval content
  ([#401](https://github.com/UiPath/coder_eval/pull/401),
  [`6405391`](https://github.com/UiPath/coder_eval/commit/64053914411ae3b82e888de3b44246a6ea2155b6))


## v0.2.0 (2026-06-11)

### Bug Fixes

- **sandbox**: Address PR review — restore -p alias, close test gaps, doc deltas
  ([#398](https://github.com/UiPath/coder_eval/pull/398),
  [`cbcfb85`](https://github.com/UiPath/coder_eval/commit/cbcfb857e6604e9758a06ffa81e6b7f982d1c647))

- **sandbox**: Clear stale artifacts on resume re-run; drop CLI aliases; review polish
  ([#398](https://github.com/UiPath/coder_eval/pull/398),
  [`cbcfb85`](https://github.com/UiPath/coder_eval/commit/cbcfb857e6604e9758a06ffa81e6b7f982d1c647))

### Features

- **sandbox**: Explicit --preservation-mode (NONE/MOVE_ON_WRITE/DIRECT_WRITE)
  ([#398](https://github.com/UiPath/coder_eval/pull/398),
  [`cbcfb85`](https://github.com/UiPath/coder_eval/commit/cbcfb857e6604e9758a06ffa81e6b7f982d1c647))

### Testing

- Replace tautological evaluate-mapping test (CodeQL constant-in-conditional)
  ([#398](https://github.com/UiPath/coder_eval/pull/398),
  [`cbcfb85`](https://github.com/UiPath/coder_eval/commit/cbcfb857e6604e9758a06ffa81e6b7f982d1c647))


## v0.1.0 (2026-06-10)

- Initial Release
