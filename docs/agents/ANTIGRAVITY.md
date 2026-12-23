---
description: >-
  Run Google Antigravity (Gemini) as the agent under evaluation in Coder Eval:
  setup, authentication, model and skill configuration, tool policies, and how
  its telemetry maps to the records.
---

# Running Google Antigravity (Gemini) in Coder Eval

## Overview

Coder Eval can run Google's **Antigravity** agent, powered by **Gemini**, as the agent under
evaluation. Set `agent.type: antigravity` in a task, and the workspace, the grading and the
reports work as for every other agent.

The [harness](../GLOSSARY.md#harness) drives the Antigravity SDK's **local harness**: the `localharness` binary that the
`google-antigravity` wheel bundles. The SDK and the binary both run in the environment: the SDK
in the replicate's adapter process, and the binary as its child. The local harness can authenticate headlessly with an API key, and its edits land
in the workspace. An unattended evaluation needs both.

<a id="1-install-the-antigravity-sdk"></a>

## Setup

The harness package `coder_eval_antigravity` is the `[antigravity]` extra. It pins
`google-antigravity` 0.1.24. Install the extra:

```bash
uv tool install 'coder-eval[antigravity]'        # or: pip install 'coder-eval[antigravity]'
```

`plan` refuses the run when the installed SDK is not the pinned version. The binary does not
answer `--version`, so the recorded harness version is the SDK's version.

<a id="2-authentication"></a>

## Authentication

Antigravity authenticates against the **Gemini Developer API** with one credential:

```bash
GEMINI_API_KEY=<your-gemini-api-key>
```

Set it in `.env` or in the environment. `plan` refuses an Antigravity task when it is not set.
The SDK sends the key to the binary in its start-up handshake, not on a command line. There is
**no base-URL, project or region setting** for this agent.

`--backend` (or `API_BACKEND`) does not route Antigravity's model calls, and the plan records no agent
route. The judge and simulator routes are still resolved as for any task (see
[API Routing](../USER_GUIDE.md#api-routing--benchmarking)).

## Usage

### Command line

```bash
coder-eval run tasks/agents/antigravity_hello_world.yaml
coder-eval run tasks/my_task.yaml --type antigravity
```

### Task definition (YAML)

```yaml
agent:
  type: antigravity
  model: gemini-3.1-pro-preview   # optional; see "Model selection"
  thinking_level: medium          # minimal | low | medium | high | xhigh (default: medium)
  plugins:
    - type: local
      path: "$SKILLS_PLUGIN_PATH"  # a plugin root or a bare skills directory
```

Two examples are in the repository: `tasks/agents/antigravity_hello_world.yaml` (the `tempdir`
driver) and `tasks/agents/antigravity_hello_world_docker.yaml` (the `docker` driver).

The fields that every harness accepts are in
[`BaseAgentConfig`](../TASK_REFERENCE.md#baseagentconfig). Antigravity adds one field of its own,
`thinking_level`.

### Model selection

The model is the first of:

1. `agent.model` in the task YAML;
2. `ANTIGRAVITY_MODEL` in the environment;
3. the built-in default, `gemini-4-hydrogen` (the SDK's own default).

Set `agent.model` in each task that you want to reproduce. The built-in default can change
between releases.

### `thinking_level`

Gemini's reasoning effort: `minimal`, `low`, `medium`, `high` or `xhigh`. The default is `medium`, which
is Google's recommended daily default. Without it, the API uses the more expensive `high`.
Thinking tokens bill as **output** tokens.

### `system_prompt`

`agent.system_prompt` goes to the SDK as `system_instructions`. The harness **appends** it to
its default system instructions; it never replaces them.

### Skills (SKILL.md)

Antigravity supports [Agent Skills](https://agentskills.io/specification) natively. Each
`agent.plugins` entry with `type: local` names a plugin root or a bare skills directory, and
`$VAR` in the path is expanded. `plan` refuses a path that offers no skill. The builder copies
the skill directories into the environment. The harness gives the staged `skills` directory to
the SDK's `skills_paths`, and it also adds that directory to the `workspaces` list. Without the
second step, the agent would find a skill and then be refused the read of its `SKILL.md` as
outside the workspace.

<a id="permissions--tools--important-differences"></a>

## Permissions and tools

Antigravity accepts `permission_mode: plan` and `bypassPermissions`. `default` and `acceptEdits`
have no Antigravity meaning: `plan` warns and ignores them, and `plan --strict` refuses them. A task that sets no `permission_mode` runs
with `bypassPermissions`. The contract and the tool names are in
[Run-Limit Parity](HARNESS_PARITY.md#what-each-harness-honours).

The uniform fields become SDK tool-call policies:

| Field | Policies |
| --- | --- |
| none set | `allow_all()`: every tool call is approved, `run_command` included |
| `allowed_tools` | `deny_all()`, then `allow(tool)` for each mapped tool, for `finish` and for `schedule` |
| `disallowed_tools` | `deny(tool)` for each mapped tool |
| `permission_mode: plan` | `deny` on the Write, Edit and Bash equivalents (read-only) |
| `permission_mode: bypassPermissions` | no extra rule |
| any of `allowed_tools`, `disallowed_tools` or `plan` | also `deny(invoke_subagent)` and `deny(run_workflow)`: no subagent runs |

Canonical tool names map to the harness's tools: `Bash` → `run_command`, `Write` →
`create_file`, `Edit` → `edit_file`, `Read` → `view_file`, `Grep` → `search_directory`, `Glob`
→ `find_file`, `LS` → `list_directory`, `Agent` → `invoke_subagent` and `run_workflow`,
`WebSearch` → `search_web`, `WebFetch` → `read_url_content`. A deny of `Agent` goes to both;
`run_workflow` runs a script of subagents. A subagent's own tool calls are outside the rules, so a
run with a tool restriction denies every subagent.
`Agent` and `Task` cannot be in an `allowed_tools` list: `plan --strict` refuses them, and `plan`
drops them with a warning when the list holds another tool. The SDK sends the rules to the
binary, and the binary evaluates them.
A specific rule outranks the wildcard rule, and a specific deny outranks a specific allow, so a
denied tool stays denied. `finish` ends a turn, and `schedule` is
how the model waits on a command that it put in the background, so both are always allowed under
an allowlist and never denied. A canonical name with no Antigravity tool restricts nothing. A
refused call is stored as an `ERROR` step with no tool call, so it is not counted as a tool call,
but it still costs the model a turn.

The binary keeps file tools inside the `workspaces` list (the workspace and the skill folders)
only when the task sets `allowed_tools`. Every other run starts from `allow_all()`, `plan` and a
run with only `disallowed_tools` included, and the pinned SDK then switches that containment off: a
file tool can read any file the agent's user can, as on Claude Code and Codex. Under
`driver: tempdir` that is the host. The boundary for an untrusted run is the docker driver.

Policies decide which calls run. The model still sees a denied tool. A policy does not limit
what a permitted `run_command` can do, so the boundary for an untrusted run is the
**sandbox**: use the [docker driver](../DOCKER_ISOLATION.md).

### Agent environment

The binary runs with these variables, so a command that would stop to ask a question answers
itself or fails instead of waiting: `CI=1`, `npm_config_yes=true`, `GIT_TERMINAL_PROMPT=0`,
`DEBIAN_FRONTEND=noninteractive`, `PIP_NO_INPUT=1`, `PAGER=cat` and `GIT_PAGER=cat`.
The values are fixed: they replace a value from the host or from `env_passthrough`. In 0.12.7
a host value wins; this launch never reads the host environment.

## Telemetry

- **Stored lines.** Each SDK step is one line in `stream.jsonl`, and `trajectory.json` is built
  from those lines. The conversation's cumulative usage (`total_usage`) is also stored, as a
  `coder_eval/usage` line: before the prompt, after each step that changed it, and after the
  stream.
- **Tool names and arguments.** Each tool maps to its canonical name (see above), and some
  argument keys are renamed (`command_line` → `command`), so a `command_executed` [criterion](../GLOSSARY.md#criterion) reads
  the same parameters on every agent. Result fields that the harness adds to a completed call
  (`exit_code`, `combined_output`, `diff_block`, `stdout`, `stderr` and others) are removed from
  the recorded parameters, so a tool's output never looks like its input.
- **Tokens.** The SDK reports no usage on a step. Each rise of the cumulative usage since the last
  stored reading closes one generation, and the first reading of a turn is its baseline, so a
  resumed conversation books only the new turn's tokens. `uncached_input` is the prompt tokens
  less the cached tokens (the binary counts the cached tokens inside the prompt). It is unmeasured
  when the cached count is missing or larger than the prompt. The reducer then refuses the
  generation, so the turn crashes. `cache_read` is the cached tokens, `output` is the candidate
  tokens plus the thinking tokens, and `reasoning` is the thinking tokens. `cache_creation` is
  **absent** (`None`): Gemini charges no cache-write fee.
- **Cost.** Antigravity reports no cost, so the rate card prices each turn. A
  `run_limits.max_usd` task needs a model that the rate card prices: `agent.model`, else
  `ANTIGRAVITY_MODEL`, else the built-in default.
- **Background commands.** The local harness moves a slow shell command to the background and
  gives the model a task id. When the model finishes its reply while such a call is still
  active, the harness closes the turn at 0.8 of the turn's budget (`turn_timeout`, or the task time
  left if that is shorter; after 10 minutes when the task sets neither), and the turn ends
  `completed`. The call stays unresolved in the [trajectory](../GLOSSARY.md#trajectory). The harness does not close any
  other turn that is still open at that point: with a budget, the runner's deadline ends it as
  `timeout`; with none, the harness waits for the stream. A job that ends inside the budget ends
  the turn as usual.

## Running in Docker

The SDK and the binary both run in the container, so they talk over a websocket on the
container's own `127.0.0.1`, and the default `bridge` network serves the task. No host
networking is needed.

The framework image has the Linux `localharness` binary and the SDK in its adapter kit. The
runtime kit does not have the binary. The default `env_passthrough` forwards `ANTIGRAVITY_MODEL`
and not `GEMINI_API_KEY`: the adapter receives the key on its stdin, and the SDK sends it in its
handshake, so no environment in the container holds it (see
[Docker Isolation](../DOCKER_ISOLATION.md#authentication)). A task that names `GEMINI_API_KEY` in
its own `env_passthrough` gets nothing more: the key reaches only the harness, through its launch.

```bash
coder-eval run tasks/agents/antigravity_hello_world_docker.yaml
```

## Known limitations

1. **No endpoint routing.** Only `GEMINI_API_KEY` and `ANTIGRAVITY_MODEL` are read. There is no
   base-URL, project, region or gateway setting.
2. **Default-model drift.** The built-in default model can change. Set `agent.model` for a
   reproducible run.
3. **Denied tools stay visible.** A policy denies a call after the model makes it, so a denied
   tool can still cost tokens on a retry.
4. **Sub-agents are recorded on the main thread.** A sub-agent's steps arrive on the same stream and
   are not grouped per sub-agent.
5. **Under `driver: tempdir` the key is readable.** The agent's environment is the host's, so a
   key that the host exports is readable by the agent's commands.

## References

- [Agent Skills specification](https://agentskills.io/specification)
- [Claude Code](CLAUDE_CODE.md), [Codex](CODEX.md), [OpenCode](OPENCODE.md), [Pi](PI.md),
  [Grok Build](GROK_BUILD.md), [Freehand](FREEHAND.md): the other harnesses.
- [Extending Coder Eval](../EXTENDING.md): how a harness registers through the SPI.
