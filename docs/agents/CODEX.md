---
description: >-
  Run OpenAI Codex as the agent under evaluation in Coder Eval — installation,
  authentication, task configuration, and how Codex telemetry maps to sandboxed,
  weighted scoring.
---

# Running OpenAI Codex in Coder Eval

## Overview

Coder Eval can run OpenAI's Codex as the agent under evaluation, via the official Codex SDK. The `CodexAgent` mirrors the structure of `ClaudeCodeAgent` and plugs into the same sandbox, scoring, and telemetry pipeline — set `agent.type: codex` in a task and the rest of the framework works unchanged.

## Setup

### 1. Install the Codex SDK

Install coder-eval with the `codex` extra:

```bash
pip install 'coder-eval[codex]'
```

This installs:
- `openai-codex` - The official Codex Python SDK (from PyPI)
- `openai-codex-cli-bin` - Platform-specific Codex CLI binaries (pulled in transitively)

### 2. Authentication

Codex requires authentication. Options:

```python
# Option 1: API Key (direct)
await codex_client.login_api_key("your-api-key")

# Option 2: ChatGPT (interactive)
await codex_client.login_chatgpt()

# Option 3: Device Code Flow
await codex_client.login_chatgpt_device_code()
```

`CodexAgent.start()` calls `login_api_key` automatically when **`CODEX_API_KEY`** is present in the environment. Without a key it falls back to any existing ChatGPT login. (Only `CODEX_API_KEY` is read — not `OPENAI_API_KEY`/`AZURE_OPENAI_API_KEY`; point `CODEX_API_KEY` at whichever endpoint's key you use.)

### Endpoint routing

| Env var | Purpose |
|---|---|
| `CODEX_API_KEY` | Auth key/token for the selected endpoint (required for headless runs). |
| `CODEX_BASE_URL` | Route to a custom endpoint. **Unset → standard OpenAI platform** (api.openai.com). Set → custom provider (gateway or Azure). |
| `CODEX_MODEL` | Fallback model when `agent.model` is unset. On Azure this is the **deployment name**. |
| `CODEX_API_VERSION` | Azure only: the required `api-version` query param. Leave unset for OpenAI/gateways. |

**Standard OpenAI:** leave `CODEX_BASE_URL` unset, set `CODEX_API_KEY` to an OpenAI `sk-…` key and `CODEX_MODEL` to a Codex/Responses-capable model.

**Azure OpenAI:**
```bash
CODEX_BASE_URL=https://<your-resource>.openai.azure.com/openai
CODEX_API_VERSION=2025-04-01-preview   # required by Azure
CODEX_MODEL=<your-deployment-name>     # deployment, not the base model id
CODEX_API_KEY=<azure-openai-key>
```
This registers a custom Codex model provider (`base_url` + `env_key=CODEX_API_KEY` + `query_params={api-version}` + `wire_api=responses`). The Codex CLI only supports the Responses wire API (it rejects `wire_api=chat` as "no longer supported"), so the protocol is fixed. If your Azure deployment requires the key in an `api-key` header rather than `Authorization: Bearer`, that needs an additional provider `http_headers`/`env_http_headers` entry — open an issue if you hit that.

coder_eval selects this provider on the Codex app-server (`--config`) and on each thread. openai-codex 0.167.x requires the app-server half: without it, every turn fails with JSON-RPC `-32600 "This chat uses custom, but your current provider is openai"`. The URL is on the app-server command line, so coder_eval rejects a `CODEX_BASE_URL` that embeds a credential (`https://user:pass@…`) with a configuration error. Put the key only in `CODEX_API_KEY`.

## Usage

### Command Line

Run a task with Codex agent:

```bash
coder-eval run tasks/agents/codex_hello_world.yaml --type codex
```

Or override agent type for all tasks in an experiment:

```bash
coder-eval run experiments/model-comparison.yaml --type codex
```

### Task Definition (YAML)

Specify Codex in task YAML:

```yaml
agent:
  type: codex
  permission_mode: acceptEdits
  allowed_tools:
    - Bash
    - Read
    - Write
  disallowed_tools:
    - Edit
  plugins:
    - type: local
      path: "$PLUGIN_PATH"

success_criteria:
  - type: file_exists
    path: "src/solution.py"
    description: "Solution file must exist"
```

Valid `permission_mode` values:
- `default` - Standard access, requires approval on failure
- `acceptEdits` - Automatically accept file edits, no filesystem restrictions
- `plan` - Read-only sandbox, approval required for any changes
- `bypassPermissions` - Full access, no approvals needed

### Skills (SKILL.md)

CodexAgent supports SKILL.md files following the [Agent Skills open standard](https://agentskills.io/specification). Skills are discovered from:

1. **config.plugins** - Local plugins with `type: local` and `path` pointing to a skills directory
2. **plugin_tools_dir** parameter - Runtime plugin directory passed to `start()`

Skills are copied to `.agents/skills/` for each turn, where the Codex CLI auto-discovers them, and removed when the turn ends. Environment variables in plugin paths (`$VAR`, `${VAR}`) are expanded at runtime.

Example with environment variable:
```yaml
agent:
  type: codex
  plugins:
    - type: local
      path: "$SKILLS_PLUGIN_PATH"
```

Set environment variable:
```bash
export SKILLS_PLUGIN_PATH=~/uipath/uipath-claude-plugins/plugins/uipath-coded-agents
coder-eval run tasks/my_task.yaml
```

## Architecture

### Class Hierarchy

```
Agent (ABC)
└── CodexAgent
    ├── Codex SDK Client (openai_codex.Codex)
    ├── Thread Management (thread_start, turn.stream)
    └── Streaming telemetry (commands, token usage, agent text)
```

### Key Methods

- **`start(working_directory)`** - Initialize Codex client and set working directory
- **`communicate(user_input, timeout, stream_callback)`** - Execute one turn with Codex
- **`stop()`** - Clean up resources
- **`get_state()`** - Return current agent state
- **`discard_pending_turn()`** - Rollback on failure

### TurnRecord Format

Each turn returns a `TurnRecord` with:
- `iteration` - Turn number
- `user_input` - The prompt sent
- `agent_output` - assembled from the streamed `agentMessage` deltas
- `commands` - `CommandTelemetry` for each shell command (`Bash`) and apply_patch file change (`Write`)
- `timestamp` - When the turn completed
- `duration_seconds` - Wall-clock execution time
- `token_usage` - input/output/cache-read token counts (from the SDK token-usage stream)
- `model_used` - the pinned `agent.model`, when set

## Implementation Details

### Timeout Handling

The agent uses a `ThreadedWatchdog` to enforce wall-clock timeouts. If a turn exceeds the deadline, a `TurnTimeoutError` is raised with a partial `TurnRecord` preserved in `pending_turn`.

### Error Recovery

On failure, the agent:
1. Sets `pending_turn` to a `crashed=True` TurnRecord with captured telemetry
2. Raises `AgentCrashError` or `TurnTimeoutError`
3. The orchestrator reads `pending_turn` and calls `discard_pending_turn()` to roll back state

### Permission and Tool Mapping

The agent maps `permission_mode` to the Codex SDK's `Sandbox`. The approval mode is **uniformly `deny_all`** for every mode — the trust boundary is the sandbox, which does vary by mode:

| `permission_mode` | `sandbox` | `approval_mode` |
|-------------------|-----------|-----------------|
| `bypassPermissions` | `full-access` | `deny_all` |
| `acceptEdits` | `workspace-write` | `deny_all` |
| `default` | `workspace-write` | `deny_all` |
| `plan` | `read-only` | `deny_all` |

`deny_all` means *run autonomously, never prompt, no server-side reviewer*: in-sandbox operations execute directly and only escalations beyond the sandbox are refused. Coder Eval uses it for every mode because the alternative (`auto_review`) adds a server-side reviewer that can spuriously return `declined` under gateway load.

`allowed_tools` / `disallowed_tools` are normalized (`Bash` → `shell`, `Write`/`Edit` → `apply_patch`, etc.) and passed as `enabled_tools` / `disabled_tools` in the thread `config`. **Note:** the Codex SDK does not currently enforce `disabled_tools`; do not rely on it as a security boundary (the agent logs a warning when it is set). The one exception is web search, below.

Codex's `web_search` tool both searches and opens pages. So the thread `config` sets `web_search = "disabled"` unless the lists permit `WebSearch` (or its Codex name, `web_search`) or `WebFetch`, and deny neither: an allowlist that names only `WebFetch` keeps it on. Codex's web search runs on the model provider's side, so no container network setting can stop it. This includes Amazon Bedrock's OpenAI endpoint.

### Context Window

`agent.context_window` is passed as `model_context_window` in the thread `config`. Codex
uses it as the model's context window, capped to the model's catalog maximum, and
auto-compacts at 90% of it. See
[Harness parity](HARNESS_PARITY.md#the-context-window-cap-per-harness).

### Tool Output Cap

`agent.tool_output_token_limit` (Codex only, default `10000`, range 1024-1000000) is passed
as `tool_output_token_limit` in the thread `config`. Codex cuts each tool output it shows the
model to this many tokens, keeping the head and the tail. The default is the cap that Codex
gives the models in its own catalog. Without it, a model that the catalog does not know gets
a fallback cap of 10,000 bytes, about a quarter of the size, so a newer model would see less
of each command output than an older one. The value is recorded in the run's `agent_config`.

Command output has a second cap. The exec tool cuts it to the `max_output_tokens` the model
may pass in each call, 10000 tokens when the model passes none, and no Codex config key
raises that default. Command output is therefore capped at the smaller of the two, so a value
above `10000` widens it only in calls where the model asks for more; it applies in full to MCP
and other tool outputs. Such a value logs a warning when the agent starts.

The value overrides a `tool_output_token_limit` in `$CODEX_HOME/config.toml`. Set it to
`null` to let that host value, or else the Codex default for the model, apply. Override it
per run with `-D agent.tool_output_token_limit=5000`.

Records written before this change reload with `tool_output_token_limit` `10000` (the field
default). Before this change Codex applied its own default (10000 tokens for catalog models,
10,000 bytes for models outside its bundled catalog such as `gpt-6.1-sol`), so compare trend
lines across this commit with that in mind.

### Reasoning Effort

`agent.sdk_options.effort` is sent as the `effort` of every turn, which overrides the
`model_reasoning_effort` in `$CODEX_HOME/config.toml`. It is one of Codex's tiers: `none`,
`minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`; a model may accept fewer, and
another key or tier is a validation error at load. Unset, the host's
`config.toml` value applies, or else the model's default. It is the same `sdk_options.effort`
key that Claude Code, OpenCode, Antigravity and Delegate take, so `-D agent.sdk_options.effort=high`
sets the effort on all five.

### Skills Discovery

The agent sets up SKILL.md files (Agent Skills open standard) in `.agents/skills/` directory:

1. Scans `config.plugins` for local plugins with `path` field
2. Checks `plugin_tools_dir` parameter passed to `start()`
3. Expands environment variables in paths (`$PLUGIN_PATH`, `${PLUGIN_PATH}`)
4. Copies each skill directory into `.agents/skills/` before every turn (real files, not symlinks), skipping any skill dir the workspace already has
5. Codex CLI auto-discovers skills in `.agents/skills/`
6. Removes the copies when the turn ends, so criteria and run artifacts never see them

### Sub-agents

A sub-agent runs on its own Codex thread, and its tool calls never reach the parent's
stream. After each turn the agent reads the child's rollout file under
`$CODEX_HOME/sessions` and records the child's calls as telemetry, nested under the
spawning `Agent` row. Spawns from multi-agent v1 (`spawnAgent`) and v2
(`subAgentActivity`) are both recovered.

- Each shell command the child ran is one `Bash` row with its own exit code, also when it
  runs longer than its script. A code-mode script that runs several commands gives one row
  per command.
- A non-zero exit is `result_status: error`. A call that Codex reports with no result is
  `result_status: unknown`: an interrupt stopped it, or it still ran when its tool call
  returned. `command_executed` with `require_success: true` counts neither. A later `wait`
  or `write_stdin` call is a row of its own and does not change that status.
- Each file the child patched is a `Write` row.
- A code-mode `exec` script that ran no command and changed no file (for example, one
  that only reads the tool list) is one `exec` row, not a `Bash` row.
- Headless Codex through 0.147 writes no command records; 0.155.1 (the SDK floor),
  0.156.1 and 0.162 do. On a CLI without records a code-mode script is one `exec`
  row, and the commands inside it are not recovered.
- A multi-agent v2 spawn names no model, so the child's generations are priced at the
  parent's model.

### Async Integration

The Codex SDK is synchronous. The agent uses `_run_async()` helper to detect and await coroutines, preserving the async interface.

## Differences from Claude Code Agent

| Feature | Claude Code | Codex |
|---------|------------|-------|
| **SDK Type** | Subprocess (CLI via JSON generator) | Sync client (app-server subprocess) |
| **Command Tracking** | Full telemetry (tool name, params, duration) | Streamed telemetry: shell → `Bash`, apply_patch → `Write` |
| **Model Selection** | Direct via `--model` or config | `agent.model` pinned into `thread_start` |
| **System prompt** | `system_prompt` appended to the default prompt (SDK `claude_code` preset) | `system_prompt` passed as `developer_instructions` on top of the Codex base prompt |
| **Session Resume** | `--resume {session_id}` | Via thread ID |
| **Permissions** | `permission_mode` + `allowed_tools` | `permission_mode` → sandbox/approval + `allowed_tools`/`disallowed_tools` → thread config |
| **Tool Enforcement** | Not enforced by Coder Eval wrapper | `enabled_tools` honored; `disabled_tools` NOT enforced by the SDK |
| **`max_turns`** | Model API calls: the CLI's `--max-turns`, plus a harness backstop | Model API calls, counted per `thread/tokenUsage/updated` and enforced on the notification pump |
| **Early stop** | Supported (cooperative `should_stop`, polled between messages) | Supported — polled after each streamed notification; the in-flight turn is interrupted best-effort |

Run-limit semantics per harness: [Run-Limit Parity](HARNESS_PARITY.md).

## Known Limitations

1. **Tool-name collapse** - Codex reports shell tools (`Read`/`Grep`/`Bash`) all as shell commands, surfaced as `Bash` telemetry; name-keyed criteria that distinguish these tools aren't meaningful across agents.
2. **`skill_triggered` criterion** - Codex has no distinct `Skill` tool (it engages a skill by reading its files via shell), so the criterion detects Codex engagement from that file-read signal (a command referencing `skills/<name>/`) instead of a `Skill` tool call. The file-read signal is weaker than Claude's explicit invocation.
3. **`disallowed_tools`** - passed to the SDK but not enforced; not a security boundary.
4. **Authentication** - Requires `CODEX_API_KEY` in the environment (point it at whichever endpoint's key you use — OpenAI, gateway, or Azure); the agent calls `login_api_key` when a key is present. `OPENAI_API_KEY`/`AZURE_OPENAI_API_KEY` are NOT read.
5. **Model field** - `TurnRecord.model_used` reflects the pinned `agent.model`; the Codex `Turn` payload itself doesn't carry the resolved model.
6. **Skills with Windows paths** - Symlink creation may fail on Windows; agent falls back to copying (slower).
7. **No `system_prompt_mode`** - `replace` semantics are Claude-Code-only. `system_prompt` is always appended as `developer_instructions`; setting `system_prompt_mode` on a Codex `agent:` block is a validation error (unknown field).

## Migrating tasks that set `system_prompt`

`system_prompt` was previously **ignored** on Codex tasks — silently dropped, so the
task ran on Codex's base prompt alone. It is now forwarded as
`developer_instructions`, layered on top of that base prompt. Any Codex task setting
the field now actually receives those instructions, so **scores are not comparable
across this boundary**. Two things to check:

- A prompt written for Claude (naming `Read`/`Grep`/`Glob`, or Claude tool etiquette)
  is now live on Codex, where those tool names don't exist.
- There is **no opt-out** (see Known Limitations #7). To restore the old behavior,
  remove `system_prompt` from the Codex variant — otherwise re-baseline.

## Future Enhancements

- [ ] Implement session-based resume (thread ID tracking)
- [ ] Strengthen the Codex `skill_triggered` signal — it currently infers engagement from a file read, weaker than Claude's `Skill` tool call
- [ ] Capture the resolved model from the SDK (vs. the pinned config value)

## Testing

Run the included test tasks:

```bash
# Basic functionality test
coder-eval run tasks/agents/codex_hello_world.yaml

# Tool restriction test (verifies disallowed_tools enforcement)
coder-eval run tasks/agents/codex_disallowed_tools_test.yaml

# Skills discovery test (requires PLUGIN_PATH environment variable)
export PLUGIN_PATH=~/path/to/skills
coder-eval run tasks/agents/codex_skills_test.yaml
```

Example unit test to verify agent setup:

```python
import pytest
from coder_eval.models import AgentKind, AgentConfig
from coder_eval.agents.codex_agent import CodexAgent
from coder_eval.agent import AgentState

def test_codex_agent_initialization():
    """Verify CodexAgent can be instantiated with valid config."""
    config = AgentConfig(
        type=AgentKind.CODEX,
        permission_mode="acceptEdits",
        allowed_tools=["Bash", "Read", "Write"],
    )
    agent = CodexAgent(config)
    assert agent.get_state() == AgentState.WORKING
    assert agent.config.type == AgentKind.CODEX

def test_tool_name_mapping():
    """Verify Claude Code tool names map to Codex SDK names."""
    from coder_eval.agents.codex_agent import _CLAUDE_TO_CODEX_TOOL_MAP

    assert _CLAUDE_TO_CODEX_TOOL_MAP["Bash"] == "shell"
    assert _CLAUDE_TO_CODEX_TOOL_MAP["Write"] == "apply_patch"
    assert _CLAUDE_TO_CODEX_TOOL_MAP["Edit"] == "apply_patch"
    assert _CLAUDE_TO_CODEX_TOOL_MAP["Read"] == "shell"

def test_permission_mode_mapping():
    """Verify permission_mode maps to a sandbox; approval is uniformly deny_all."""
    from coder_eval.agents.codex_agent import (
        _CODEX_APPROVAL_MODE,
        _PERMISSION_MODE_TO_SANDBOX,
    )

    assert _PERMISSION_MODE_TO_SANDBOX["acceptEdits"] == "workspace-write"
    assert _PERMISSION_MODE_TO_SANDBOX["plan"] == "read-only"
    # Approval is the same for every permission mode — no per-mode mapping.
    assert _CODEX_APPROVAL_MODE == "deny_all"
```

## References

- [Codex SDK Documentation](https://developers.openai.com/codex/sdk)
- [Codex CLI Guide](https://developers.openai.com/codex/cli)
- [Codex GitHub Repository](https://github.com/openai/codex)
