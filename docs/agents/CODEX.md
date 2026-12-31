---
description: >-
  Run OpenAI Codex as the agent under evaluation in Coder Eval: setup,
  authentication and endpoint routing, task configuration, skills, and how the
  Codex stream maps to the records.
---

# Running OpenAI Codex in Coder Eval

## Overview

Coder Eval can run OpenAI's Codex as the agent under evaluation, through the official Codex
SDK. Set `agent.type: codex` in a task, and the workspace, the grading and the reports work as
for every other agent.

The [harness](../GLOSSARY.md#harness) package `coder_eval_codex` is the `[codex]` extra. It pins `openai-codex`
0.156.1, which brings the matching `openai-codex-cli-bin` binary. The SDK runs in the
replicate's adapter process inside the environment, and for each attempt it starts
`codex app-server` there and talks to it over stdio. The contract
accepts binary versions from 0.156.1 up to, but not including, 0.157.0 (see
[Run-Limit Parity](HARNESS_PARITY.md#how-each-harness-reports)).

<a id="1-install-the-codex-sdk"></a>

## Setup

Install the extra:

```bash
uv tool install 'coder-eval[codex]'        # or: pip install 'coder-eval[codex]'
```

A local run uses the binary from the `openai-codex-cli-bin` package, not a `codex` that is on
your `PATH`: that one is often an older release. Under `driver: docker`, the image supplies the
pinned binary. `plan` refuses the run when the installed SDK or binary is not the pinned
version.

<a id="2-authentication"></a>
<a id="endpoint-routing"></a>

## Authentication and endpoint routing

The harness reads these settings:

- `CODEX_API_KEY`: the key for the selected endpoint. Required for a headless run. The adapter
  gets it on its stdin, puts it in the app-server's environment only and sends it in the SDK's
  own login request, never on a command line. `OPENAI_API_KEY` and
  `AZURE_OPENAI_API_KEY` are **not** read: put the key of your endpoint in `CODEX_API_KEY`.
- `CODEX_BASE_URL`: a custom endpoint. When it is not set, Codex uses the standard OpenAI
  platform. When it is set, the harness registers a custom model provider (a gateway or Azure)
  and selects it on the app-server's command line and on the thread. A process list shows that
  command line, so `plan` refuses a URL that is not http(s) with a host, that has a malformed
  host or port (port 0 included), or that carries a user name or password, a query or a fragment: put the key in `CODEX_API_KEY` and the `api-version`
  in `CODEX_API_VERSION`. Never put a token in the URL's path.
- `CODEX_MODEL`: the model when `agent.model` is not set. On Azure this is the **deployment
  name**.
- `CODEX_API_VERSION`: Azure only, the `api-version` query parameter. Leave it unset for OpenAI
  and for gateways.

`--backend` (or `API_BACKEND`) does not route Codex's model calls, and the plan records no agent
route. The judge and simulator routes are still resolved as for any task (see
[API Routing](../USER_GUIDE.md#api-routing--benchmarking)).

**Standard OpenAI:** leave `CODEX_BASE_URL` unset. Set `CODEX_API_KEY` to an OpenAI key and
`CODEX_MODEL` (or `agent.model`) to a model that supports the Responses API.

**Azure OpenAI:**

```bash
CODEX_BASE_URL=https://<your-resource>.openai.azure.com/openai
CODEX_API_VERSION=2025-04-01-preview   # Azure requires it
CODEX_MODEL=<your-deployment-name>     # the deployment, not the base model id
CODEX_API_KEY=<azure-openai-key>
```

With a custom endpoint, `plan` refuses a task when neither `agent.model` nor `CODEX_MODEL` names
a model. The provider always uses the Responses wire API: the pinned binary does not support
the chat API.

## Usage

### Command line

```bash
coder-eval run tasks/agents/codex_hello_world.yaml
coder-eval run tasks/my_task.yaml --type codex
```

### Task definition (YAML)

```yaml
agent:
  type: codex
  model: gpt-5.5          # optional; else CODEX_MODEL
  effort: "low"          # optional
  plugins:
    - type: local
      path: "$PLUGIN_PATH"
```

The Codex `agent:` block adds one field of its own, `effort`: the reasoning effort sent on each
turn of the root thread, one of `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` and
`ultra`. `effort: none` sends the value `none`. Without the field, no effort is sent and the
model's default applies. A sub-agent runs at the effort the binary gives it when it spawns.
The run records the requested effort (`agent.effort`). The stream reports no applied effort for a
turn, so none is read back.
The block also accepts the
fields that every harness accepts; see [`BaseAgentConfig`](../TASK_REFERENCE.md#baseagentconfig).
Of those, Codex honours `system_prompt` and `plugins` only. A task that sets `permission_mode`,
`allowed_tools` or
`disallowed_tools` is refused at `plan --strict` (see
[Run-Limit Parity](HARNESS_PARITY.md#what-each-harness-honours)). Without `--strict`, `plan` drops such a field with a warning for now. `system_prompt_mode` is a Claude
Code field, and the Codex config refuses it as unknown.

Every app-server that a Codex turn starts pins a 10000-token tool output cap and switches web
search off, for each thread it opens, a sub-agent's included. No task setting changes the two pins.

<a id="migrating-tasks-that-set-system_prompt"></a>

### `system_prompt`

`system_prompt` goes to the thread's `developer_instructions`. Codex adds these instructions
**on top of** its own base prompt; the harness never replaces the base prompt.

A prompt written for Claude Code can name tools such as `Read`, `Grep` or `Glob`. Codex does not
have these tools: it reads and searches through its shell. Before you run such a task on Codex,
read its `system_prompt` again. There is no mode that turns the field off: to run on the Codex
base prompt alone, remove `system_prompt` from the Codex [variant](../GLOSSARY.md#variant) of the task.

<a id="skills-discovery"></a>

### Skills (SKILL.md)

Each `agent.plugins` entry with `type: local` names a plugin root or a bare skills directory.
`$VAR` in the path is expanded. `plan` refuses a path that offers no skill. The builder copies
the skill directories into the environment. Before each turn, the harness copies each skill into
`.agents/skills/` in the working directory, where Codex finds them, and the copy replaces what the
agent left there. The harness removes the copies when the turn ends, so a
[criterion](../GLOSSARY.md#criterion) does not see them. `.agents` is also on the default ignore
list, and the kept workspace drops it. Under `driver: tempdir` the agent's HOME is the user's, so
Codex also offers the skills in `~/.agents/skills`. For a skills eval that must see only the plugin
under test, use `sandbox.driver: docker`.

```bash
export PLUGIN_PATH=~/path/to/my-plugin
coder-eval run tasks/agents/codex_skills_test.yaml
```

<a id="permission-and-tool-mapping"></a>

## Permissions and the sandbox

Codex runs every thread with `sandbox: full-access` and `approval_mode: deny_all`. `deny_all`
means: run on its own, never ask for approval, use no server-side reviewer. Codex's own OS
sandbox is not the boundary. **The boundary is the task's driver**: use `driver: docker` for
untrusted evaluations (see [Docker Isolation](../DOCKER_ISOLATION.md)). A declined call, a call
that was refused, is recorded as `permission_denied`.

Codex has no top-level setting that restricts its built-in shell and patch tools, so coder-eval
does not map `permission_mode` or the tool lists onto it. It refuses them instead. A task that
sets no `permission_mode` records `null`: Codex has no mode.

## Sessions

Each [replicate](../GLOSSARY.md#replicate) keeps one Codex thread. The first turn starts it. A later turn resumes it in a
new app-server process, with the same options as the first turn. `CODEX_HOME` is
`<agent HOME>/.codex`: under docker the replicate's own, under tempdir the user's.

## Telemetry

- **Notifications.** Each notification from the app-server is one line in `stream.jsonl`.
  `trajectory.json` is built from those lines.
- **Generations.** A billed token-usage update closes one generation, unless it repeats the
  previous billed total of the thread: the app-server sends that copy again before a reconnect.
  Its blocks are the items in the order they arrived.
- **First-output latency.** Each main-thread agent step records `first_output_latency_ms` in
  [`AgentStepExtension`](../RECORD_FORMAT.md#agentstepextension): the milliseconds from request
  dispatch (the first `userMessage` item before any output, or for later steps the previous
  generation's close when no tool call remained open at that close) until the first output item
  of that step started. Sub-agent steps leave it `None`. The two stamps come from the same
  container clock and are not clipped to the host bracket; an unmeasured, inverted, or
  longer-than-attempt interval is recorded as `None`. A `contextCompaction` preserves the request
  start when no billed cut closes it; a billed cut sets the next step's start to that cut's
  window end (`None` when nothing stamped the window, such as a bare `contextCompaction`, or
  when a tool call remained open). Because retries (`will_retry: true`) do not reset the start, the
  latency includes app-server retries and backoff — read it alongside `provider_retries`. A
  request that ends before any recorded block (for example, a timeout while waiting for the first
  output) emits no generation and therefore records no latency, so a mean over recorded steps
  omits the longest waits. The field is written only to `trajectory.json` (not reports,
  `index.jsonl`, or the Evalboard bridge) and is separate from the four-bucket timing identity
  (`head_ms`, `generation_ms`, `tool_ms`, `tail_ms`).
- **Tokens.** `uncached_input` is the input minus the cached tokens and the cache-write tokens.
  It is unmeasured when one of the three counts is missing, or when the cache counts are larger
  than the input. On the main thread, the reducer then refuses the generation, so the turn
  crashes. `cache_creation` is the cache-write tokens, `cache_read` is the cached tokens, `output`
  is the output tokens and `reasoning` is the reasoning tokens. The rate card prices a cache write
  at its own rate (GPT-5.6 on), and only `run_limits.count_cache_creation` adds it to the input
  and total token budgets, as on Claude Code.
- **Cost.** Codex reports no cost, so the rate card prices each turn. A `run_limits.max_usd`
  task needs a model that the rate card prices.
- **Sub-agents.** When a turn starts a sub-agent, the harness reads the sub-agent's rollout
  file from `CODEX_HOME` after the turn, stores its generations in `stream.jsonl`, and then
  decodes them. A replay of the stream therefore needs no file access. A multi-agent v2 spawn (a
  `subAgentActivity` item of kind `started`) is recorded as the same `Agent` call as a v1 spawn.
  A code-mode `exec` script in the sub-agent's rollout is recorded as the `Bash` and `Write` calls
  that it ran, each with its own result; a script that recorded no call (CLI 0.147 and earlier)
  stays one `exec` call.
- **Tool names.** A shell command maps to the canonical `Bash`, and a file change or a patch
  maps to `Write`. A criterion written against the canonical names therefore reads a Codex run
  too.

<a id="architecture"></a>
<a id="class-hierarchy"></a>
<a id="key-methods"></a>
<a id="turnrecord-format"></a>
<a id="implementation-details"></a>
<a id="async-integration"></a>

## How the harness works

**A turn.** The SDK runs in the replicate's adapter process, inside the environment. For each
attempt, the adapter makes sure that `CODEX_HOME` exists and copies the staged skills into
`.agents/skills/`. Then the SDK's async client starts `codex app-server`. When `CODEX_API_KEY` is
set, the adapter puts it in the app-server's environment only and logs in with it. It starts the
thread (or resumes it on a later turn), and sends the prompt. When the turn ends, the adapter
removes the copies. The runner stores each notification
in `stream.jsonl` before anything decodes it. After the turn, the harness reads the rollout of
each sub-agent through the environment.

**The records.** Each try at a turn is one [`TurnEntry`](../RECORD_FORMAT.md#turnentry) in
`trajectory.json`: its outcome, its usage, its cost, its model and its final reply. The steps and the tool
calls come from the stored notifications, so a replay of `stream.jsonl` gives the same records.

### Timeout handling

When `run_limits.turn_timeout` runs out, the runner asks the adapter to stop. The adapter sends
Codex's own `turn/interrupt` at once, also when the stream is quiet, and then closes the client.
The runner kills an adapter whose turn does not end within the interrupt budget, and starts a new
one. The turn ends with status `timeout` (see
[What a timeout looks like](HARNESS_PARITY.md#what-a-timeout-looks-like)). When the stream is
quiet for 120 s while a generation is open and no tool runs, the runner ends the turn as
`crashed`.

### Error recovery

The decoder classifies an `error` notification, and a `turn/completed` whose status is
`failed`, by its structured `codexErrorInfo` code (stored as `codex_error_info`), never by its
message:

| Code | Kind | Retried |
| --- | --- | --- |
| `usageLimitExceeded`, `sessionBudgetExceeded`, `serverOverloaded`, `rateLimitExceeded`, whatever its HTTP status | `agent_rate_limit` | yes, 5 times, from 60 s |
| `contextWindowExceeded` | `agent_context_limit` | no |
| any other code with HTTP status 429 | `agent_rate_limit` | yes, 5 times, from 60 s |
| any other code with HTTP status 401 or 403 | `agent_auth_error` | no |
| any other code with HTTP status 402 | `agent_billing_error` | no |
| `unauthorized` | `agent_auth_error` | no |
| any other code | `agent_crash` | yes, twice, from 5 s |

The rows apply in order: the first row that matches gives the kind.

An error that the app-server marks `will_retry: true` is not an error of the turn: the server
tries the request again itself. The turn record keeps it under `provider_retries` (the time, the
kind, the code, the message and the HTTP status), and the log shows one WARNING for it. The runner retries an attempt only when the attempt started no
tool call. Each attempt starts a new app-server process.

<a id="differences-from-claude-code-agent"></a>

### Differences from Claude Code

- **System prompt.** Codex appends `system_prompt` to its base prompt. It has no
  `system_prompt_mode`, so it cannot replace the base prompt.
- **Permissions and tools.** Codex does not honour `permission_mode`, `allowed_tools` and
  `disallowed_tools`. `plan --strict` refuses them. Without `--strict`, `plan` drops them with a
  warning. The driver is the boundary.
- **Tool names.** Reads and searches are `Bash` calls, and a file change is a `Write` call.
- **Cost.** Codex reports no cost, so the rate card prices each turn, its cache-write tokens
  included.
- **Skills.** Codex finds skills in `.agents/skills/`. It has no `Skill` tool.

The limits that each harness honours are in [Run-Limit Parity](HARNESS_PARITY.md).

### Testing

The unit tests of the harness are in `harnesses/coder_eval_codex/tests/`, and `make test` runs
them. They decode recorded streams and need no key.

The live suite runs Codex against a real model: a smoke turn, a staged skill, a sub-agent, the
deadline and a resume in a new process, on the local driver and the docker driver. It also runs
the task's mock commands on the host, on the local driver only. It skips when `CODEX_API_KEY` is not set:

```bash
uv run pytest tests/live/harness/test_codex_live.py -m live -v -n 0
```

The example tasks in `tasks/agents/codex_*.yaml` run one Codex task end to end, for example
`coder-eval run tasks/agents/codex_hello_world.yaml`.

## Known limitations

1. **Tool-name collapse.** Codex runs reads and searches through its shell, so they are `Bash`
   calls. A criterion that tells `Read`, `Grep` and `Bash` apart does not mean the same thing on
   Codex.
2. **`skill_triggered`.** Codex has no `Skill` tool. It engages a skill by reading the skill's
   files, so the criterion finds a tool call whose arguments name `skills/<name>/`. That signal is
   weaker than Claude Code's explicit `Skill` call.
3. **No permission or tool-list control.** `permission_mode`, `allowed_tools` and
   `disallowed_tools` are refused at `plan --strict`. Without `--strict`, `plan` drops such a field with a warning for now.
4. **Authentication.** Only `CODEX_API_KEY` is read, on the host. A login that the server refuses
   is a diagnostic line on the stored stderr, and the turn goes on with the key in the
   app-server's environment. The key is not in the default `env_passthrough`.

<a id="future-enhancements"></a>

**Planned work.** This page keeps no list of planned work. Thread resume
works (see [Sessions](#sessions)). The weak `skill_triggered` signal is limitation 2 above.
The record names the model that the app-server applied: its answer to `thread/start` (or
`thread/resume`) is stored in `stream.jsonl`, and its `model` is the applied model in
`execution.json`. So the model is named whether `agent.model`, `CODEX_MODEL` or the server's own
default chose it.

## References

- [Codex SDK documentation](https://developers.openai.com/codex/sdk)
- [Codex CLI guide](https://developers.openai.com/codex/cli)
- [Codex GitHub repository](https://github.com/openai/codex)
- [Claude Code](CLAUDE_CODE.md), [Antigravity](ANTIGRAVITY.md), [OpenCode](OPENCODE.md),
  [Pi](PI.md), [Grok Build](GROK_BUILD.md), [Freehand](FREEHAND.md): the other harnesses.
- [Extending Coder Eval](../EXTENDING.md): how a harness registers through the SPI.
