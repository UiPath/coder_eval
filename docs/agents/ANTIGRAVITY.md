---
description: >-
  Run Google Antigravity (Gemini) as the agent under evaluation in Coder Eval —
  installation, authentication, model and skill configuration, and how its
  telemetry maps to sandboxed, weighted scoring.
---

# Running Google Antigravity (Gemini) in Coder Eval

## Overview

Coder Eval can run Google's **Antigravity** agent — powered by **Gemini** — as the
agent under evaluation. Set `agent.type: antigravity` in a task and the rest of the
framework (sandbox, scoring, telemetry, reports) works unchanged.

Under the hood `AntigravityAgent` drives the Antigravity SDK's **local harness**
(the `localharness` binary bundled in the wheel) rather than the branded `agy` CLI
or the remote Interactions API. The local harness is the only surface that can (a)
authenticate headlessly with an API key and (b) make edits land in the sandbox
working directory — both required for an unattended eval.

## Setup

### 1. Install the Antigravity SDK

```bash
pip install 'coder-eval[antigravity]'
```

This pulls in `google-antigravity` (pinned to `0.1.24`), whose wheel bundles the
platform `localharness` binary. As with the other agents the SDK is imported lazily
— a base install without the extra still runs end-to-end; Antigravity tasks fail at
dispatch with a clear hint to install the extra.

### 2. Authentication

Antigravity authenticates against the **Gemini Developer API** with a single
credential:

```bash
GEMINI_API_KEY=<your-gemini-api-key>
```

Set it in `.env` (or the environment). That is the *only* credential Antigravity
reads — there is **no base-URL, project, or region override** for this agent
(unlike Codex's `CODEX_BASE_URL` / Azure routing). If `GEMINI_API_KEY` is unset the
SDK raises a clear error on first use.

> The `--backend` flag (`direct` / `bedrock`) governs *Claude* routing only; it has
> no effect on the Antigravity agent.

## Usage

### Command line

```bash
coder-eval run tasks/agents/antigravity_hello_world.yaml --type antigravity
```

Or override the agent type for every task in an experiment:

```bash
coder-eval run experiments/model-comparison.yaml --type antigravity
```

### Task definition (YAML)

```yaml
agent:
  type: antigravity
  model: gemini-3.1-pro-preview   # optional; see "Model selection" below
  thinking_level: medium          # minimal | low | medium | high | xhigh (default: medium)
  plugins:
    - type: local
      path: "$SKILLS_PLUGIN_PATH"  # a directory of skills (SKILL.md), env-expanded

run_limits:
  max_turns: 5
  task_timeout: 360
  turn_timeout: 300

success_criteria:
  - type: file_exists
    path: "hello.py"
    description: "hello.py must be created"
```

Two runnable examples ship in the repo:

- `tasks/agents/antigravity_hello_world.yaml` — `tempdir` driver
- `tasks/agents/antigravity_hello_world_docker.yaml` — `docker` driver

### Model selection

The resolved model is the first of:

1. `agent.model` in the task YAML
2. `ANTIGRAVITY_MODEL` in the environment
3. the built-in default, **`gemini-4-hydrogen`** (the SDK's own default)

> **Note:** the shipped example tasks pin `gemini-3.1-pro-preview`. Pin `agent.model`
> explicitly in any task you care about reproducing — don't rely on the built-in
> default, which tracks the current recommended coding model and may change.

### `thinking_level`

Antigravity exposes a `thinking_level` field (`minimal` / `low` / `medium` /
`high` / `xhigh`, default `medium`) that maps to Gemini's thinking budget. This is
Antigravity-specific — Claude Code and Codex don't take this field. Thinking tokens
are billed as **output** tokens (see [Telemetry](#telemetry)).

`sdk_options.effort` also sets the thinking level, under the key that the other agent
types use for effort. It accepts only the five levels above: `max` is a validation
error. `sdk_options.effort` overrides a `thinking_level` of `medium`, the
default. If you set `sdk_options.effort` and a different `thinking_level` that is not
`medium`, that is also a validation error.

### `system_prompt`

`agent.system_prompt` is passed to the SDK as `system_instructions`, whose string
shorthand maps to `TemplatedSystemInstructions` — a named section **appended** to
the harness's default system instructions, never a replacement. This matches the
append-only semantics of the shared config field across agents (Claude Code appends
via the `claude_code` preset; Codex via `developer_instructions`).

### Skills (SKILL.md)

Antigravity supports [Agent Skills](https://agentskills.io/specification)
(`SKILL.md`) natively. Skill directories are discovered from:

1. `agent.plugins` entries with `type: local` and a `path` (env vars in the path are
   expanded at runtime), and
2. the runtime plugin directory passed to `start()`.

For each source, the harness is handed whichever of `<source>/skills` or `<source>`
directly contains subdirectories with a `SKILL.md`. Unlike Codex — which copies
skills into `.agents/skills/` — Antigravity is given the search-path roots directly
via the SDK's `skills_paths`, and those roots are also added to the harness
`workspaces` allowlist (otherwise the agent would find a skill but be denied the
`SKILL.md` read as out-of-workspace). The agent logs a loud warning if a skills path
can't be resolved or if zero skills are discovered.

## Permissions & tools — important differences

**Antigravity ignores `permission_mode`.** The local harness runs in a single
unconditional mode: every tool call (including `run_command`) is approved via an
allow-all policy, and file tools are restricted to the configured `workspaces` (the
sandbox working directory plus any skill roots).

**`allowed_tools` / `disallowed_tools` are enforced** by mapping the Claude tool names
onto the harness's builtin tools (`Bash` → `run_command`, `Read` → `view_file`, `Write` →
`create_file`, `Edit` → `edit_file`, `Glob` → `find_file`, `Grep` → `search_directory`,
`Task` → `invoke_subagent`, `WebSearch` → `search_web`, `WebFetch` → `read_url_content`).
The SDK's deprecated name `start_subagent` is read as `invoke_subagent`. `Skill` has no
builtin and is skipped. `finish`, `schedule` and `invoke_subagent` always stay on, the
last so the harness keeps its default system prompt. When the lists do not allow `Task`,
`run_workflow` is turned off, and both `invoke_subagent` and `run_workflow` are denied by
policy.

`run_command` also gets non-interactive environment variables (`CI=1`,
`npm_config_yes=true`, `GIT_TERMINAL_PROMPT=0`, `DEBIAN_FRONTEND=noninteractive`,
`PIP_NO_INPUT=1`, `PAGER=cat`), each only where the environment does not already set it.

The trust boundary for an Antigravity run is therefore the **sandbox**, not the
agent config. Run untrusted tasks under the [Docker driver](../DOCKER_ISOLATION.md);
the `tempdir` driver is not a security boundary. This mirrors the reality that the
`bypassPermissions`-equivalent behavior is always on for this backend.

`permission_mode` still exists on the config for schema uniformity but has no runtime
effect here — don't rely on it to gate Antigravity.

## Telemetry

Each `communicate()` call is one logical turn; the standard `TurnRecord` is built by
the shared `EventCollector`, so Antigravity runs report the same per-turn structure
as every other agent.

- **Tool-name normalization.** Antigravity's built-in tool names are mapped to the
  canonical Claude-style names so cross-agent criteria work: `run_command` → `Bash`,
  `create_file` → `Write`, `edit_file` → `Edit`, `view_file` → `Read`,
  `search_directory` → `Grep`, `find_file` → `Glob`, `list_directory` → `LS`,
  `invoke_subagent` and `run_workflow` → `Task`, `search_web` → `WebSearch`,
  `read_url_content` → `WebFetch`. Argument keys are also
  normalized (e.g. `command_line` → `command`) so `command_executed` criteria key on
  the same params across agents.
- **Tokens.** Gemini usage maps to Coder Eval's four buckets: uncached input, cache
  read (`cached_content_token_count`), output, and **`cache_creation` is always 0**
  (Gemini bills no separate cache-write). Thinking tokens are folded into **output**.
  Per-generation usage is cut into `AssistantMessage`s that sum exactly to the turn
  total, so there is typically no reconciliation residual.
- **Commands.** Each tool call is captured as `CommandTelemetry` with status, an
  untruncated `result_summary`, error message, and duration. Harness-appended result
  fields (`exit_code`, `combined_output`, `diff_block`, `stdout`/`stderr`, …) are
  stripped from the recorded `parameters` so tool *output* never leaks into the
  recorded call — which also keeps it from false-positiving a `skill_triggered`
  substring match.

## Known limitations

1. **No endpoint routing.** Only `GEMINI_API_KEY` + `ANTIGRAVITY_MODEL` are read —
   there is no base-URL, project, region, or gateway override.
2. **Default-model drift.** The runtime fallback (`gemini-4-hydrogen`) may differ from
   what a given release's docs or example tasks pin; always set `agent.model`
   explicitly for reproducible runs.
3. **`kill_sync()` is best-effort.** The SDK's cancel/disconnect are async-only, so
   the watchdog's synchronous kill only flips agent state to `ERROR`; real teardown
   happens on the subsequent async `stop()`.
4. **`permission_mode` does not confine the harness.** Every mode runs
   `policy.allow_all()`; coder_eval's write boundary is the sandbox driver, and a
   headless eval has no human to approve anything.
5. **`max_turns` is counted by the harness.** One `communicate()` is a single SDK turn
   here, so the harness counts model API calls itself (a MODEL step at a new
   `step_index` opens one) and enforces the cap on the step loop. See
   [Run-Limit Parity](HARNESS_PARITY.md).
6. **Shell commands over ~10s are moved to the background.** The localharness has a
   10-second maximum synchronous wait; past it the command becomes a background task
   and the model gets a task id, not a result. The turn polls for that result instead
   of finalizing on an idle step stream, so slow work does complete — but only an
   orphaned `run_command` is waited on, the wait is bounded by 80% of `turn_timeout`
   (10 minutes when the task sets none), and a job that outlives it (typically a server
   the model left running) is force-closed as `result_status: unknown` and graded
   normally rather than as a timeout.
   Measured in [Run-Limit Parity](HARNESS_PARITY.md).

## Running in Docker

The `docker` driver works the same as for other agents (see
[Docker Isolation](../DOCKER_ISOLATION.md)). The `localharness` binary ships inside
the image via the `[antigravity]` extra, and `GEMINI_API_KEY` + `ANTIGRAVITY_MODEL`
are on the container env passthrough allowlist, so they are forwarded automatically.

```bash
coder-eval run tasks/agents/antigravity_hello_world_docker.yaml
```

## References

- [Agent Skills specification](https://agentskills.io/specification)
- [Codex Agent Guide](CODEX.md) — the sibling third-party-agent guide
- [Claude Code Agent](CLAUDE_CODE.md) — the default agent
- [Extending Coder Eval](../EXTENDING.md) — how agents register via the plugin SPI
