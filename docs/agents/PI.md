---
description: >-
  Run Pi, the pi Node coding agent, as the agent under evaluation in Coder
  Eval: setup, provider authentication, model selection, the config fields and
  their flags, and how its event stream maps to the records.
---

# Running Pi in Coder Eval

## Overview

[Pi](https://pi.dev/) is a Node terminal coding agent (the `pi` CLI). Coder Eval runs it in
**JSON print mode**, one process per turn:

```bash
pi -p --mode json --no-context-files --no-approve \
   --session-dir <dir> --session-id <id> [--model <provider/id>] --thinking <level> \
   [--skill <dir>] [tool flags] [--append-system-prompt <text>] -- "<prompt>"
```

`--mode json` writes **newline-delimited JSON events** on stdout, one event per line. The runner
stores each line in `stream.jsonl`, and the [harness](../GLOSSARY.md#harness) decodes the lines into the [trajectory](../GLOSSARY.md#trajectory), as for
every other agent.

Pi is model-agnostic, so it is a cheap way to evaluate many open-weight models (Kimi, DeepSeek,
GLM and others) through one agent. Pi honours every uniform field: `system_prompt`, `plugins`,
`allowed_tools`, `disallowed_tools`, and `permission_mode: plan` and `bypassPermissions`.

## Setup

### 1. Install the Pi CLI

Pi is a **Node** CLI, not a Python package:

```bash
npm install -g @earendil-works/pi-coding-agent
pi --version
```

The harness package `coder_eval_pi` is the `[pi]` extra (`uv tool install 'coder-eval[pi]'`) and
has no third-party Python dependency. The contract accepts Pi 0.85.0 and later (see
[Run-Limit Parity](HARNESS_PARITY.md#how-each-harness-reports)). Under `driver: docker`, the
framework image supplies a pinned CLI.

### 2. Authentication

Pi names a model as `provider/id` and reads the provider's key from the environment. Under
`driver: tempdir` the agent's environment is the host's, so the CLI reads it there:

```bash
export OPENROUTER_API_KEY="sk-or-..."   # OpenRouter (any model)
```

`--backend` (or `API_BACKEND`) does not route Pi's model calls, and the plan records no agent
route. The judge and simulator routes are still resolved as for any task (see
[API Routing](../USER_GUIDE.md#api-routing--benchmarking)).

## Usage

### Command line

```bash
coder-eval run tasks/pi_smoke_test.yaml
coder-eval run tasks/my_task.yaml -D agent.type=pi -D agent.model=openrouter/moonshotai/kimi-k3
```

### Task definition (YAML)

```yaml
agent:
  type: "pi"
  model: "openrouter/moonshotai/kimi-k3"   # provider-prefixed model id
  permission_mode: "bypassPermissions"
  thinking_level: "medium"                 # optional: reasoning effort (see below)
```

### Model selection

`agent.model` goes to `--model` as written, so it must be Pi's `provider/id` form. The provider
prefix selects the credential. For example, `openrouter/moonshotai/kimi-k3` uses OpenRouter and
`OPENROUTER_API_KEY`.

Pi speaks OpenRouter natively, so it does **not** need the LiteLLM proxy.

> On some OpenRouter accounts a model is blocked by an account **guardrail**
> (`404 "model blocked by guardrail"`). That is an account setting, not a Coder Eval problem.
> Change it at [openrouter.ai/settings/privacy](https://openrouter.ai/settings/privacy), or pick
> another model.

The fields that every harness accepts are in
[`BaseAgentConfig`](../TASK_REFERENCE.md#baseagentconfig).

### `thinking_level`

Pi adds one field of its own, `thinking_level`: Pi's reasoning effort, passed as `--thinking`. It accepts `off`, `minimal`,
`low`, `medium`, `high`, `xhigh` or `max`. The default is `medium`.

<a id="enforced-config-fields"></a>

### Config fields and their Pi flags

Each field becomes a Pi flag:

| Field | Pi flag |
| --- | --- |
| `model` | `--model <provider/id>` |
| `thinking_level` | `--thinking <level>` |
| `system_prompt` | `--append-system-prompt <text>` (appended, semantics `append`) |
| `allowed_tools` | `--tools <csv>`, or `--no-tools` when no name has a Pi equivalent |
| `disallowed_tools` | `--exclude-tools <csv>`; with an allowlist, the denied names are removed from `--tools` |
| `permission_mode: plan` | the Write, Edit and Bash equivalents join the denied set |
| `plugins` | `--skill <staged plugin root>/skills` |

Canonical tool names map to Pi's own tools through the tool map (`Bash` → `bash`, `Edit` →
`edit`, `multiedit` and `patch`, `Glob` → `find`, `LS` → `list` and `ls`, and so on). A canonical
name with no Pi equivalent restricts nothing. An allowlist of only such names disables every
tool. The contract and the tool names are in
[Run-Limit Parity](HARNESS_PARITY.md#what-each-harness-honours).

### Unenforced config fields

Pi has none: it enforces every uniform field. Only two `permission_mode` values, `default` and
`acceptEdits`, have no Pi meaning. `plan` warns and ignores them; `plan --strict` refuses them
(see [Permissions](#permissions)).

## Permissions

`permission_mode: plan` is read-only: the Write, Edit and Bash equivalents are denied.
`permission_mode: bypassPermissions` runs every permitted tool without approval. `default` and
`acceptEdits` have no Pi meaning: `plan` warns and ignores them, and `plan --strict` refuses
them. A task that sets no `permission_mode`
runs with `bypassPermissions`. Every run passes `--no-approve`, so a
run never waits for approval.

## Skills

coder-eval stages every `plugins:` entry, a plugin root or a bare skills directory, and passes
the staged `skills` directory with `--skill`. Pi can therefore run activation suites.
`skill_triggered` finds Pi's engagement from its tool calls: the agent reads the `SKILL.md`, and
the `Read` call's path names `skills/<name>/`. Only skills reach Pi: a plugin's agents, hooks,
commands and MCP servers do not.

Pi lists the staged skills in its prompt only when `read` or `bash` is in its final tool set
(Pi 0.87.1). So `plan` refuses a task with `plugins` whose `allowed_tools`, `disallowed_tools`
and `permission_mode` leave neither, for example `allowed_tools: [Grep]`, and names the field
that removed them. For an allowlist, add `Read` or `Bash` to it. For a deny list, remove `Read`
or `Bash` from it. For `permission_mode: plan`, which denies `Bash`, add `Read` to the
allowlist. Or remove `plugins`. coder-eval does
not add the tool for you, because that would grant a tool the task did not allow.

<a id="multi-turn-and-simulation"></a>

## Sessions and dialogs

A standard task gets its answer from one Pi invocation: Pi runs its own multi-step agent loop
there. A dialog task runs one invocation per user turn, and the agent must remember earlier
turns. The harness mints one session id per [replicate](../GLOSSARY.md#replicate) (`coder-eval-<12 hex>`) and passes the same
`--session-id` on every turn. `--session-dir` is `<agent HOME>/.pi/coder-eval-sessions`, inside
the environment, so the session goes with the replicate and never lands in the workspace.

## Telemetry

| Pi event | Becomes |
| --- | --- |
| `session` | the session id that the record keeps |
| `turn_start` | the start of one generation, and of its model request |
| `message_update` (`text_start`, `thinking_start`, `toolcall_start`) | an output item starts |
| `message_update` (`text_delta`) | reply text |
| `tool_execution_start` | a tool call starts |
| `tool_execution_end` | the tool call ends |
| `turn_end` | the end of the generation, with its tokens and, when present, its cost |

**Tokens** come from `turn_end.message.usage`, once per turn. Pi's `input` is already the fresh
slice, so it is `uncached_input`. `cacheRead` and `cacheWrite` are the cache buckets. Reasoning
tokens are already inside `output`, and they stay visible as `reasoning`. A bucket that the
usage object omits is unmeasured: `reasoning` is unmeasured on a provider that gives no
breakdown. A `turn_end` with no usage object, or one that omits `input` or `output`, measured
nothing. The reducer refuses such a step, so a turn that reported no token telemetry is a crashed
turn, not a clean empty success.

**First-output latency.** `first_output_latency_ms` on an agent step is the time from `turn_start` to
the first output item. Each retry that Pi makes is a step of its own, so the value starts again
there. A try that failed before any output is `None`, and the backoff is in no step's value. After a
retry Pi can wait for about 2 s more before it sends the request, and the value includes that wait.

**Cost.** Pi reports a cost (`usage.cost.total`) for some providers, and the record keeps it.
The contract does not promise a cost (`reports_cost: no`), so a `run_limits.max_usd` task needs
a model that the rate card prices.

**Tool names and arguments** map to the canonical vocabulary (`write` → `Write`, `read` →
`Read`, `bash` → `Bash`), and a `Read`, `Write` or `Edit` call's `path` becomes `file_path`. One
`command_executed` [criterion](../GLOSSARY.md#criterion) therefore scores the same on Claude Code, Codex, OpenCode and Pi.

### Auto-retry

Pi retries a provider error itself, inside the same invocation: it starts a new agent cycle on
the same stream. So an `agent_end` event does not end the turn. The turn ends when the process
exits, when the runner stops it, when it stalls, or at the runner's deadline.

**Errors.** A `turn_end` whose `stopReason` is `error` is held as a pending `agent_crash`. When Pi
retries, a later step that does not end in an error clears it, and the turn stays `completed`. An error on the last step crashes the turn when it
ends. The runner starts a fresh attempt only when the failed one made no tool call; otherwise
the turn stays crashed, because a retry would run the tool calls again. Every Pi provider error is an `agent_crash`, a rate limit and a
failed login too, so it gets the crash retry policy and not its own: Pi's stream carries no
status.

### Drift is crashed, not scored

The decoder skips an event type that it does not know. When a Pi upgrade renames the events, a
turn can end cleanly with no model turn, tool call, text or usage in the record. Such a turn is
`crashed`, with the reason "the harness ended the turn cleanly but reported no model turn, tool
call, text or usage". It is not graded as an empty success. Look at the raw lines in the
replicate's `stream.jsonl` to find the new event names.

## Running in Docker

Pi **works under `--driver docker`**. The framework image has a pinned Pi CLI, and the default
the agent's launch carries `OPENROUTER_API_KEY` from the host, with no `env_passthrough` entry:

```bash
export OPENROUTER_API_KEY="sk-or-..."
coder-eval run tasks/pi_smoke_test.yaml --driver docker
```

**Use the docker driver for untrusted Pi runs.** Tool restrictions limit which tools the model
can call, not what a permitted `bash` call can do, so the **container** is the boundary. Under
`tempdir` there is no boundary, and the agent runs with the host's permissions. Add another
provider's key with `sandbox.docker.env_passthrough_extra` (see
[Docker Isolation](../DOCKER_ISOLATION.md#authentication)).

## Known limitations

- **No sub-agent attribution.** Pi's stream does not expose nested generations, so tokens cannot
  be grouped per sub-agent.
- **The CLI never inherits stdin.** `pi -p` reads a non-TTY stdin to the end before it writes
  anything. The runner starts it with stdin on `/dev/null`.
- **The stop lands between events.** Pi declares `cooperative_stop`, so `stop_early` and the
  tool-call cap work. The runner stops the process between events, not in the middle of a tool.
  Pi streams its tool events as they happen, so the cap overshoots by at most one call.
- **A coder-eval credential does not reach Pi in a container.** Under `driver: docker`, a
  coder-eval credential such as `ANTHROPIC_API_KEY` reaches only the harness that owns it, so a Pi
  agent on an `anthropic/…` model has no key there. Use an OpenRouter model, or another
  provider's key added with `sandbox.docker.env_passthrough_extra`.

## References

- [Pi](https://pi.dev/)
- [Extending Coder Eval](../EXTENDING.md): Pi is the worked `cli` example there.
- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md)
