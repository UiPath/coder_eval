---
description: >-
  Configure and run the default Claude Code agent in Coder Eval: its agent
  fields, direct, Bedrock and LiteLLM routing, permission modes, host-setting
  isolation, skills, early stop and token telemetry.
---

# Running Claude Code in Coder Eval

## Overview

**Claude Code is the default agent** in Coder Eval: `agent.type: claude-code`. The [harness](../GLOSSARY.md#harness)
package `coder_eval_claude` is part of the base install, and it pins `claude-agent-sdk`. Most
tasks and tutorials assume it. This page is the reference for its fields, its authentication
and its telemetry. For the task schema that every agent shares, see the
[Task Definition Guide](../TASK_DEFINITION_GUIDE.md) and the
[task reference](../TASK_REFERENCE.md).

`experiments/default.yaml` sets `agent.type: claude-code`, so a task can omit `type`. The same
file gives Claude Code a default model under `agent.by_type.claude-code`, and no
`allowed_tools` list, so a task that sets none is offered the CLI's own tools, with `Glob` and
`Grep` pre-approved inside the workspace. It sets no
`permission_mode`, so a task that sets none runs with `bypassPermissions`.

## Setup

Install coder-eval and the Claude Code CLI:

```bash
uv tool install coder-eval        # or: pip install coder-eval
npm install -g @anthropic-ai/claude-code
```

The harness runs the `claude` CLI that it finds on the environment's `PATH`. It never runs the
CLI bundled in the Python SDK by itself: on a host that has only the SDK wheel, put the directory
of `claude_agent_sdk/_bundled/claude` on `PATH`. Under `driver: docker`, the image supplies a
pinned CLI. The contract accepts Claude Code 2.0.0 and later (see
[Run-Limit Parity](HARNESS_PARITY.md#how-each-harness-reports)).

On a host that runs as root, the CLI refuses `bypassPermissions` outside a container unless
`IS_SANDBOX` is `1` or `CLAUDE_CODE_BUBBLEWRAP` is `1`, `true`, `yes` or `on`, so the first turn of
a `driver: tempdir` run fails with a config error: export `IS_SANDBOX=1` on a disposable host, or
set `agent.permission_mode: acceptEdits`.

Give model credentials (see [Authentication](#authentication)), then run:

```bash
coder-eval run tasks/hello_date.yaml     # claude-code is the default
```

## Authentication

The route follows the `--backend` flag, or the `API_BACKEND` variable: `direct` (the default),
`bedrock` or `litellm`.

### Direct (default)

`--backend direct` calls the Anthropic API. The CLI finds its own credential. It accepts:

- `ANTHROPIC_API_KEY` in the environment or in `.env`;
- `CLAUDE_CODE_OAUTH_TOKEN`, a subscription token;
- `ANTHROPIC_AUTH_TOKEN`, a bearer token for the gateway that `ANTHROPIC_BASE_URL` names;
- a cached `claude login` session. A local run (`driver: tempdir`) uses your own HOME, so a
  keychain login works as in your own shell.

A container cannot reach the keychain. Under `driver: docker`, set `ANTHROPIC_API_KEY`,
`CLAUDE_CODE_OAUTH_TOKEN`, or `ANTHROPIC_AUTH_TOKEN` with `ANTHROPIC_BASE_URL` (see
[Docker Isolation](../DOCKER_ISOLATION.md#authentication)).

When more than one credential is set, the agent uses `ANTHROPIC_AUTH_TOKEN`, then
`CLAUDE_CODE_OAUTH_TOKEN`, then `ANTHROPIC_API_KEY`. Its launch sets the others to `""`, so
the agent does not use them. The start line of each replicate names the one it uses
(`auth <NAME>`).

On the direct evaluation backend (see [API Routing](../USER_GUIDE.md#api-routing--benchmarking)),
the `llm_judge` criterion calls the Anthropic API and needs `ANTHROPIC_API_KEY`. The `agent_judge`
criterion runs Claude Code on the first Claude credential that is set.

### AWS Bedrock

`--backend bedrock` routes through Bedrock with bearer-token authentication. Set these in
`.env`:

- `AWS_BEARER_TOKEN_BEDROCK`: the Bedrock bearer token. Required.
- `AWS_REGION`: the Bedrock region, for example `eu-north-1`. Required.
- `BEDROCK_MODEL`: the default model for the route. Required.
- `BEDROCK_SMALL_MODEL`: the small, fast model. When it is not set, the main model is used.

`plan` refuses the route and names each missing variable. The harness sets
`CLAUDE_CODE_USE_BEDROCK=1` for the CLI. `agent.model`, `--model` or `-D agent.model=…` wins over
`BEDROCK_MODEL`. A bare alias becomes the regional inference profile (`eu.`, `us.`, `apac.`,
`global.`) of its Bedrock id: a dated alias such as `claude-haiku-4-5-20251001` takes `-v1:0`, and
`schema/inputs/routing.py::BEDROCK_MODEL_IDS` lists the aliases that the date rule cannot give
(`claude-haiku-4-5`, `claude-opus-4-6`). An id with a region prefix is used as it is.

### LiteLLM

`--backend litellm` sends the CLI's requests to a LiteLLM proxy. Set `LITELLM_BASE_URL` (an
`http` or `https` URL), `LITELLM_AUTH_TOKEN` and `LITELLM_MODEL`. `LITELLM_SMALL_MODEL` is
optional. Under the direct and LiteLLM routes, the harness blanks an inherited
`AWS_BEARER_TOKEN_BEDROCK`, so a stray token cannot select Bedrock.

> **For benchmarks, use the direct API.** The CLI reports accurate tokens and cost there.

<a id="agent-config-surface"></a>

## Agent fields

A task sets these fields under `agent:`, or an experiment [variant](../GLOSSARY.md#variant) sets them. The fields that
every harness accepts (`model`, `permission_mode`, `allowed_tools`, `disallowed_tools`,
`plugins`, `system_prompt`, `ignore_patterns`) are in the generated
[`BaseAgentConfig`](../TASK_REFERENCE.md#baseagentconfig) reference. What each harness does with
them is in [Run-Limit Parity](HARNESS_PARITY.md#what-each-harness-honours). Claude Code enforces
all of them, and it accepts all four permission modes: `default`, `acceptEdits`, `plan` and
`bypassPermissions`. Only the `agent:` block of an `agent_judge` [criterion](../GLOSSARY.md#criterion) reads
`ignore_patterns`. `plan` refuses a non-empty task-level value. For the template copy, use
`sandbox.ignore_patterns`.

```yaml
agent:
  type: claude-code
  model: claude-haiku-5-5      # optional; omit to use the route's default
  permission_mode: acceptEdits
  allowed_tools: ["Read", "Write", "Bash", "Skill"] # the tools offered; Skill loads the plugins
  disallowed_tools: ["WebSearch"]
  setting_sources: []                   # [] = no host settings (see below)
  plugins:
    - type: local
      path: "$SKILLS_PLUGIN_PATH"
  system_prompt: "You are a careful engineer."
  claude_settings:
    permissions:
      deny: ["Read(//etc/**)"]
  sdk_options:
    effort: high
```

Claude Code adds these fields of its own:

- **`system_prompt_mode`**: `append` (default) or `replace`. `append` puts `system_prompt` after
  the SDK's `claude_code` preset, so the default guidance stays. `replace` sends
  `system_prompt` as the **whole** system prompt, with no preset. `replace` needs a
  `system_prompt`; the config refuses it without one. Judge
  sub-agents use `replace`, so the grader never carries the coding-agent persona.
- **`claude_settings`**: the value passed to the CLI's `--settings`. A mapping is sent as JSON.
  A string is a settings file path that the CLI reads. Use `permissions.deny` to block tools or
  paths. Mappings merge deeply across config layers.
- **`sdk_options`**: `ClaudeAgentOptions` fields that coder-eval does not own, for example
  `effort`. `plan` refuses a key that is not a `ClaudeAgentOptions` field, and the config
  refuses a key that coder-eval owns (`model`, `permission_mode`, the tool lists, `plugins`,
  `system_prompt`, `settings`, `cwd`, `env`, `resume` and others). Set those through their own
  fields. The config also refuses `client_app`, `user` and `max_buffer_size`: only the SDK's own
  transport reads them, and coder-eval replaces that transport.
- **`setting_sources`**: which host setting sources the CLI reads (`user`, `project`, `local`).
  When it is not set, it becomes `["project"]`, so `.mcp.json` is found. See
  [Host-setting isolation](#host-setting-isolation).

**`allowed_tools` restricts and pre-approves.** It names the built-in tools the CLI offers
(`--tools`), and those tools run without a prompt. A permission rule such as `Bash(git:*)`
offers its tool (`Bash`) and limits which commands run without a prompt. An `mcp__` name is
pre-approved, and MCP tools stay offered by their server. A list of only `mcp__` names offers no
built-in tool. Unset or `[]` offers the CLI's own set, and the launch pre-approves `Glob(./**)` and
`Grep(./**)`: the CLI offers both tools only when they are pre-approved, and the rule approves a
search inside the workspace only. Under `default` or `acceptEdits` a search outside the workspace is refused. A
name the headless CLI does not have, such as `TodoWrite`, is
dropped. A call to a tool that the CLI does not offer is refused and recorded as
`permission_denied`. `permission_mode: plan` denies `Write`, `Edit` and `Bash` whatever the list says. To remove
one tool from the CLI's own set, use `disallowed_tools`. A task that stages skills
(`agent.plugins`) with a set list must name `Skill` in it, and must not name `Skill` in
`disallowed_tools`, or `coder-eval plan` refuses the task.

The harness always adds `ToolSearch` and `Monitor` to `disallowed_tools`: `ToolSearch` so the
Bedrock backend offers the same tools as the others, and `Monitor` because it runs its command in
the background, and the turn would end at the agent's first reply.

> **A deny rule in `claude_settings` needs the CLI's absolute-path form.** Write
> `Read(//abs/path/**)`, with two slashes. The CLI reads a single leading slash as relative to
> the settings file, and an inline `--settings` JSON has no file, so such a rule matches
> nothing. A deny rule wins over `allowed_tools`: a `Read` deny also blocks a pre-approved `Grep`
> of that path.

> **System-prompt reproducibility.** In `append` mode the preset leaves out its dynamic
> sections (the working directory, git status, auto-memory). The system prompt then stays the
> same across runs, which keeps prompt caching and run comparison intact. The CLI puts that
> content in the first user message instead, so the agent loses nothing. The default prompt
> still depends on the CLI version, and each record keeps the version that ran (see
> [the record format](../RECORD_FORMAT.md#harnessinfo)).

### Migrating tasks that set `system_prompt`

`system_prompt` appends to the Claude Code default prompt, because the default
`system_prompt_mode` is `append`. The agent keeps the default's static guidance, for example
parallel tool calls and the tool preferences. A task that must run with its own prompt as the
whole system prompt sets `system_prompt_mode: replace`. The two modes can change the agent's
behaviour, so do not compare scores across them.

### Setting fields from the CLI

Each of these fields merges through `-D` (`--set`):

```bash
coder-eval run tasks/hello_date.yaml \
  -D agent.model=claude-haiku-5-5 \
  -D agent.permission_mode=plan \
  -D agent.sdk_options.effort=high
```

<a id="sandbox-isolation"></a>

## Host-setting isolation

`setting_sources` controls whether the host project's settings reach the run. The default
(`["project"]`) lets the CLI find `.mcp.json`. It also loads the project's `CLAUDE.md`, settings
and hooks, which can add many kilobytes to every API call and raise cache-creation tokens and
cost.

**For a task that needs no host MCP server, set `setting_sources: []`.** The run is then
isolated from the host's `CLAUDE.md`, settings and hooks. Judge sub-agents and the user
simulator always use `[]`.

<a id="skills--plugins"></a>

## Skills and plugins

- **Skills.** Claude Code engages a skill with an explicit `Skill` tool call. The
  [`skill_triggered`](../CRITERIA.md#skill_triggered) criterion finds that call and scores
  skill-activation suites.
- **Plugins.** Give `plugins: [{type: local, path: …}]`. `path` names a plugin root
  (`<path>/skills/<name>/SKILL.md`) or a bare skills directory (`<path>/<name>/SKILL.md`), and
  `$VAR` in it is expanded. `plan` refuses a path that offers no skill, and it records a digest
  of each skill. The builder copies **only the skill directories** into the environment, and
  the CLI gets one local plugin per entry. A plugin's agents, commands, hooks and MCP servers do
  not travel.

<a id="early-stop"></a>

## Early stop and run limits

Claude Code declares `cooperative_stop`. When a live criterion carries a `stop_early:` block,
a single-shot run ends at the next boundary once its armed criteria are decided. The runner
also stops the turn at `run_limits.max_tool_calls`, `max_turns` and the token and USD budgets.
To stop the turn, the runner sends SIGINT to the CLI's process group and then reaps it. See
[`RunLimits`](../TASK_REFERENCE.md#runlimits) and
[the criteria reference](../CRITERIA.md#live-observable-criteria-only).

`run_limits.max_turns` counts main-thread model responses across the whole task. A sub-agent's
responses do not count.

## Telemetry

The harness reads the CLI's `stream-json` lines. Every line is kept in the [replicate](../GLOSSARY.md#replicate)'s
`stream.jsonl`, and `trajectory.json` is built from those lines, so the record can always be
rebuilt (`coder-eval aggregate --rederive`).

- **Tokens per generation.** The CLI writes several lines for one API message. The decoder
  waits until the message settles, books the input buckets once, and splits the message's real
  output count over its lines. The steps therefore add up to what the API billed.
- **First-output latency.** `first_output_latency_ms` on a main-thread agent step is the time from the
  CLI's `requesting` line to the first content block. It includes the retries that the CLI
  makes before a block is finished, with their backoff, and leaves out an automatic compaction. A
  stream that breaks after a finished block starts a new request, and the time between is in the
  `generation_ms` of the step that broke off. It needs CLI 2.1.108 or later. When one message
  gives several steps, only the first step has the value. It is also `None` on a
  sub-agent step, and on a request that failed or that the CLI sent again without streaming, so a
  mean leaves out some of the longest waits.
- **The turn total.** The authoritative total comes from the CLI's cumulative `modelUsage`,
  which includes sub-agent use that the per-message lines under-report. The turn's cost is the
  sum of the `costUSD` values in it when each model that burned tokens has one; else it is the
  line's `total_cost_usd`. A resumed CLI reports the totals of its whole session, so
  the decoder subtracts what the same session reported at the end of the previous turn.
- **Sub-agents.** A sub-agent's generations are nested under the tool call that started them,
  on their own thread.
- **A stopped turn.** A turn that the runner stops ends before the CLI's final result line.
  Its usage then comes from the per-message lines and the rate card, and it can be a little
  lower than the bill.

The record format is in [RECORD_FORMAT](../RECORD_FORMAT.md):
`trajectory.json` for the steps and the attempts, `execution.json` for the harness version,
`grades.jsonl` for the grade.

<a id="lifecycle--robustness"></a>

## Lifecycle

- **Session resume.** A later turn of the same replicate starts a new CLI process with
  `resume` set to the session id that the earlier turn reported.
- **Timeouts.** The runner owns `turn_timeout` and `task_timeout`. At a deadline it interrupts
  the CLI, reaps its process group, and ends the turn as `timeout`.
- **Crashes.** A CLI that dies during a turn ends the turn as `crashed`. The runner
  retries an attempt only when the failed one made no tool call.
- **Silent requests.** The stall limit covers a message that has started. A request that stays silent
  before its message starts, after a complete message or one that broke after a finished block, runs
  to the turn deadline and ends as `timeout`, which is not retried.
- **Retried requests.** A request that the CLI retries by itself (a rate limit, an overloaded
  API, a server error) does not end the turn. The turn record keeps each retry of the main
  agent's requests under `provider_retries`, and the log shows one WARNING for it. A sub-agent's
  retries are not recorded.

## References

- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md): the task schema.
- [User Guide](../USER_GUIDE.md): the CLI, the backends and the environment variables.
- [Codex](CODEX.md), [Antigravity](ANTIGRAVITY.md), [OpenCode](OPENCODE.md), [Pi](PI.md),
  [Grok Build](GROK_BUILD.md) and [Freehand](FREEHAND.md): the other harnesses.
- [Extending Coder Eval](../EXTENDING.md): how a harness registers through the SPI.
