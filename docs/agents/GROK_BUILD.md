---
description: >-
  Run Grok Build, xAI's grok coding-agent CLI, as the agent under evaluation in
  Coder Eval — installation, the xAI, Azure Foundry and AWS Bedrock endpoints,
  reasoning effort, the enforced and unenforced config fields, telemetry, and
  Docker.
---

# Running Grok Build in Coder Eval

## Overview

[Grok Build](https://x.ai/cli) is xAI's terminal coding agent, the `grok` CLI (a
single Rust binary). Coder Eval drives it headless:

```bash
grok --prompt-file <GROK_HOME>/prompt-1.txt --verbatim --output-format streaming-json \
     --cwd <workdir> -m <model> --always-approve -s <session-uuid>
```

`--output-format streaming-json` streams **newline-delimited JSON events** on
stdout. `GrokBuildAgent` reduces that stream into the standardized event protocol
and lets `EventCollector` build the `TurnRecord`, as for every other harness.

Each agent gets its own generated `GROK_HOME` (a temporary directory) that holds
the CLI's `config.toml`, its sessions and its logs. The generated config points
the CLI at your endpoint, turns off telemetry, auto-update and side features, and
stops the CLI from reading `~/.claude`, `~/.cursor` and Codex settings. The
directory is removed when the agent stops.

The harness was verified against `grok` **1.0.112** with Grok 4.7 served from
Azure Foundry, and with `us.xai.grok-4.7` on AWS Bedrock through the tool-image
proxy (see [AWS Bedrock](#aws-bedrock)).

## Setup

### 1. Install the Grok Build CLI

```bash
curl -fsSL https://x.ai/cli/install.sh | bash
grok --version     # grok 1.0.112 (…)
```

> A community project also installs a command named `grok`
> (`superagent-ai/grok-cli`). It is a different tool. Check that `grok --version`
> prints `grok <version> (<commit>)`.

The `coder-eval[grok-build]` extra carries **no Python dependencies** — the agent
shells out to the binary and imports no third-party package:

```bash
uv sync --extra grok-build   # documents the opt-in; installs no extra packages
```

If the binary is missing, the task fails at `start()` with an error that names
the install command. This failure and the other `start()` failures below are
recorded as `agent_config_error` and are not retried.

### 2. Authentication

`agent.api_key_env` is the **name** of the environment variable that holds the
API key (default `XAI_API_KEY`). The CLI sends the key as a Bearer token. Only
the variable name is written into the generated config, never the key. If the
variable is unset or empty, the task fails at `start()` with an error that names
the variable.

```bash
export XAI_API_KEY="xai-..."            # xAI's own endpoint
export AZURE_FOUNDRY_KEY="..."          # or a key for a custom endpoint
```

Coder Eval also reads keys from `.env`.

## Azure Foundry

Set `base_url` to the Foundry resource's OpenAI-compatible base and name the key
variable. `model` is required with `base_url`: it is the model id sent on the
wire. Any config layer can supply it: the task can set `base_url`, and a variant,
`--model` or `-D agent.model=` can set `model`.

A task with no `model` inherits `claude-sonnet-4-6` from `experiments/default.yaml`.
The agent cannot send a Claude model to a Grok endpoint, so a Claude model id fails
at `start()` with an error that tells you to set `agent.model`. Set `model` in the
task, or pass `-D agent.model=grok-4.7` (or `--model grok-4.7`).

```yaml
agent:
  type: "grok-build"
  model: "grok-4.7"
  base_url: "https://<resource>.openai.azure.com/openai/v1"
  api_key_env: "AZURE_FOUNDRY_KEY"
  sdk_options:
    effort: "low"
```

- Do not append `/chat/completions`: the CLI adds the path itself, and the config
  rejects a `base_url` that ends with it, or that has a query string.
- Foundry accepts the key as `Authorization: Bearer`, which is what the CLI sends.
- Foundry's `grok-4.7` accepts the effort tiers `minimal`, `low`, `medium`,
  `high` and `xhigh`. It rejects `none` and `max` with HTTP 400.

## AWS Bedrock

Bedrock serves `grok-4.7` on its OpenAI-compatible endpoint. Use the cross-region
inference profile `us.xai.grok-4.7` as the model: Bedrock rejects the plain
`xai.grok-4.7` id with HTTP 400. Name a Bedrock API key variable as
`api_key_env`:

```yaml
agent:
  type: "grok-build"
  model: "us.xai.grok-4.7"
  base_url: "https://bedrock-runtime.us-east-2.amazonaws.com/openai/v1"
  api_key_env: "AWS_BEARER_TOKEN_BEDROCK"
```

**Tool-result images.** When the agent reads an image file, the CLI sends the
image inside the `role: tool` message of the tool result. Bedrock rejects that
with HTTP 400 (`unsupported_parameter`); it accepts the same image in a `user`
message. So for a `bedrock-runtime` host the agent starts a small proxy on
`127.0.0.1` and points the CLI's generated `base_url` at it. The proxy keeps the
tool message's text (plus the note "(image attached in the next message)") and
inserts one `user` message with the labelled images after the tool messages.
Every other request goes to the real endpoint unchanged, and the response streams
back unchanged. A body that the proxy cannot parse also goes out unchanged. The
proxy refuses a request body larger than 256 MiB (HTTP 413) and accepts at most
64 open connections. It logs no header values and no request bodies.

- `tool_images_as_user` controls this: unset (the default) turns it on for a
  `bedrock-runtime` (or `bedrock-runtime-fips`) host only; `true` turns it on for
  any `base_url` (Azure Foundry accepts the moved shape too); `false` turns it off
  (an image read on Bedrock then fails with `agent_invalid_output`, not retried).
  `true` with no `base_url` fails at `start()`; `false` with no `base_url` is a
  no-op.
- The proxy runs from `start()` to `stop()`, so a dialog uses one proxy for all its
  turns. When it is on, `environment_info.grok_tool_images_as_user` is `true`, and
  `grok_base_url_host` still names the real host. The row does not record how many
  requests had images moved: `environment_info` is read once, after `start()`, so
  the agent logs that count at `stop()`.
- Under `--driver docker` the proxy runs in the task container with the agent, and
  under `network: llm_only` its upstream call goes through the egress sidecar. The
  allowlist is still the real `base_url` host.

`tasks/grok_build_image_smoke_test.yaml` checks this path: the agent must open
`code.png` with its Read tool and write the text in the image to `answer.txt`.

```bash
export AWS_BEARER_TOKEN_BEDROCK="..."
uv run coder-eval run tasks/grok_build_image_smoke_test.yaml \
  -D agent.model=us.xai.grok-4.7 \
  -D agent.base_url=https://bedrock-runtime.us-east-2.amazonaws.com/openai/v1 \
  -D agent.api_key_env=AWS_BEARER_TOKEN_BEDROCK
```

Add `--driver docker` (and optionally `-D sandbox.docker.network=llm_only`) to run
it in a container built with `make docker-image-grok`.

## Usage

### Command line

```bash
uv run coder-eval run tasks/grok_build_smoke_test.yaml \
  -D agent.base_url=https://<resource>.openai.azure.com/openai/v1 \
  -D agent.api_key_env=AZURE_FOUNDRY_KEY
uv run coder-eval run tasks/my_task.yaml --type grok-build -D agent.model=grok-4.7
```

### Task definition (YAML)

```yaml
agent:
  type: "grok-build"
  model: "grok-4.7"
  permission_mode: "bypassPermissions"
  sdk_options:
    effort: "medium"
```

With no `base_url`, the CLI uses xAI's own endpoint with `XAI_API_KEY`. If
`api_key_env` names another variable, its value is passed to the CLI as
`XAI_API_KEY`. This route is supported in code but was not verified live.

### Reasoning effort

`sdk_options.effort` is passed as `--reasoning-effort`. The config accepts the
CLI's own set: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`. A model
can accept fewer (see Azure Foundry above). With a custom `base_url`, the
generated model entry declares exactly the configured tier, which the CLI needs
before it sends any effort. Unset sends no effort, and the model's default
applies.

### Context window

`context_window` is written on the model's entry in the generated config
(`context_window = N`) and drives the CLI's auto-compaction. The range is
`>= 32768` tokens, and `model` must be set.

### Enforced config fields

| Field | How |
|---|---|
| `model` | `-m <model>`, plus the generated model entry when `base_url` is set |
| `base_url` / `api_key_env` | the generated model entry (`base_url`, `env_key`) |
| `sdk_options.effort` | `--reasoning-effort <tier>` |
| `system_prompt` | `--rules <text>` (appended, semantics `append`) |
| `permission_mode` | `--permission-mode plan` for `plan`; `--always-approve` otherwise |
| `context_window` | `context_window` on the generated model entry |
| `plugins` | each resolved skills dir is listed in the config's `[skills] paths` |
| `max_turns` (run limit) | `--max-turns N` |
| `response_timeout` | `[models] inference_idle_timeout_secs` in the generated config, and the env var `GROK_HEADLESS_RETRY_DEADLINE_SECS` |
| `tool_images_as_user` | the generated model entry's `base_url` points at the local image proxy (see [AWS Bedrock](#aws-bedrock)) |

### Unenforced config fields

`allowed_tools` / `disallowed_tools` are **not** forwarded as a tool list. The
shared default (`experiments/default.yaml`) names Claude tools such as `Glob` and
`Skill` that have no grok equivalent, so forwarding them with `--tools` would
remove real tools. Two parts are applied:

- The web tools the lists do not permit are removed with
  `--disallowed-tools web_search,web_fetch` (only the refused ones), and a refused
  `WebSearch` also passes `--disable-web-search`.
- When `disallowed_tools` names `Agent`, the agent passes `--no-subagents`.

`system_prompt_file` is not read by the agent. `start()` logs a warning that names
each unenforced field that is set.

## Permissions

Headless approvals cannot be answered, so every `permission_mode` except `plan`
passes `--always-approve`; `plan` passes `--permission-mode plan`. Thus
`acceptEdits` and `default` also approve every shell command. Use
`bypassPermissions` (or `plan`) to state what the CLI really does. The sandbox
driver is the isolation boundary.

## Multi-turn and simulation

A standard task reaches its solution inside a single `communicate()` call; the CLI
runs its own multi-step loop there. A dialog task calls `communicate()` once per
user turn. The agent keeps one session id for its life: the first call passes
`-s <uuid>` (create), later calls pass `-r <uuid>` (resume). Sessions live under
the agent's `GROK_HOME`. If the first turn crashed before the CLI created the
session, the next turn creates it again. `grok_session_id` is recorded under
`environment_info`.

## Telemetry

| grok event | Becomes |
|---|---|
| first `text` / `thought` after a `usage` | `TurnStartEvent` (a new generation) |
| `text` | `TextChunkEvent` + `agent_output` |
| `usage` | one `AssistantMessage` + `TurnEndEvent` |
| `tool_call` | `ToolStartEvent`; the call joins the message of the preceding `usage` |
| `tool_call_update` (`completed` / `failed`) | `ToolEndEvent` |
| `end` | the turn total, stop reason and (when present) cost |
| `error` | a crashed turn |

- **Tokens.** Each `usage` line is one model response. `input_tokens` is uncached
  input; `cache_read_input_tokens` and `cache_creation_input_tokens` map to the
  cache buckets. `reasoning_tokens` bill at the output rate, so they fold into
  `output_tokens` and also stay visible as `reasoning_tokens` per message. The
  turn total is `end.usage` when the stream reports a complete one, else the sum
  of the lines. Summing the buckets across `TurnRecord.messages` equals
  `token_usage`.
- **Cost.** On Azure Foundry the stream carries no cost, so the rate card prices
  the turn (`grok-4.7`: $2.00 input, $0.50 cached input, $6.00 output per 1M
  tokens). The rate card is keyed by `agent.model`, which is also the deployment
  name sent on the wire. A deployment with another name (for example `my-grok`)
  is therefore not priced: its cost shows as 0 and `run_limits.max_usd` cannot
  fire. The agent logs a warning at start when this occurs. To get a cost, name
  the deployment after a priced model id (for example `grok-4.7`), or register a
  rate for your deployment name with `register_pricing()` (see
  [Extending Coder Eval](../EXTENDING.md)). The rate card has no long-context
  tier, so a prompt above 200k input tokens is under-priced. When the stream does report `total_cost_usd`, that
  value is used.
- **Tools.** Names and argument keys are normalized to the canonical vocabulary:
  `run_terminal_command` → `Bash`, `read_file` → `Read` (`target_file` →
  `file_path`), `write` → `Write`, `search_replace` → `Edit`, `grep` → `Grep`,
  `list_dir` → `LS` (`target_directory` → `path`), `todo_write` → `TodoWrite`,
  `spawn_subagent` → `Agent`. A shell command that exits non-zero is recorded as
  a tool **error**, although the CLI reports it as `completed`.
- **Sub-agents.** Sub-agent lines are interleaved in the same stream with no tag.
  While one `spawn_subagent` call is open, its generations carry
  `parent_tool_use_id` and do not count as main turns. With two or more open at
  once, they stay unattributed.
- **`message_id`** is synthesized per generation (`<turn_id>-msg-<n>`): the stream
  has no response id.

### Failure classification

An `error` line ends the turn as a crash, classified from the structured status
the CLI puts in it:

- The headless retry deadline (`error_kind: retry_deadline`) is `agent_timeout`,
  whatever the status. It is not retried: the CLI already waited the whole
  deadline, retries included. Raise `agent.response_timeout` for a slow endpoint.
- 401/403 is `agent_auth_error`, 402 `agent_billing_error` (both not retried),
  429 `agent_rate_limit` and 5xx `agent_api_error` (both retried).
- Any other 4xx (for example 400, 404, 413, 422: the provider rejected the
  request) is `agent_invalid_output`. It is not retried: the same request would
  fail the same way. 408, 409 and 425 can be transient and stay `agent_crash`.
- Any other error line is `agent_crash`, which is retried.

The crash reason keeps the line's `error_kind` and `http_status`. Runs from
before this classification are not comparable on `error_category` or attempt
counts: a retry deadline was `agent_crash` with three attempts and is now
`agent_timeout` with one; a rejected 4xx is now `agent_invalid_output` with one.

### Drift is crashed, not scored

A turn whose CLI exits cleanly fails when:

- the stream carried **no content event** (`text`, `thought`, `tool_call`,
  `tool_call_update`, `usage`, `end`, `error`, `max_turns_reached`). The
  housekeeping events (`available_commands`, `plan`, `auto_compact_*`) do not
  count, because every stream opens with `available_commands`. The error names
  the unrecognized event types it saw, and JSON lines that are not objects.
- the stream sent `end` but no line carried token usage.

A stop or a max-turns cut is exempt. The tested CLI version is 1.0.112.

## Running in Docker

Grok Build **is supported under `--driver docker`**, on an image that contains
`grok`. The shared image leaves it out by default; build it in with:

```bash
make docker-image-grok        # = make docker-image INSTALL_GROK=1
```

With `INSTALL_GROK=1`, `docker/Dockerfile` installs the pinned `grok` binary and
checks its SHA-256 (x86_64 and aarch64). On an image without `grok`, the task fails
at `start()` with an `agent_config_error` that names `make docker-image-grok`, and
it is not retried. The docker driver forwards the variable that `agent.api_key_env` names (default
`XAI_API_KEY`), so a Foundry key reaches the container with no
`env_passthrough_extra`. Other agents' containers do not get it. `evaluate
<run_dir>` names this variable and the `base_url` host in its consent prompt,
because both come from the recorded config:

```bash
export AZURE_FOUNDRY_KEY="..."
uv run coder-eval run tasks/grok_build_smoke_test.yaml --driver docker \
  -D agent.base_url=https://<resource>.openai.azure.com/openai/v1 \
  -D agent.api_key_env=AZURE_FOUNDRY_KEY
```

Under `network: llm_only`, the derived allowlist is the `base_url` host (else
`api.x.ai:443`, which is not verified yet). With the generated config, the CLI contacted no other host in
the spike (see [Docker Isolation](../DOCKER_ISOLATION.md)). The variable must
exist on the host, or the in-container `start()` fails and names it.

## Known limitations

- **The CLI has two 300 s limits.** The *idle timeout* abandons a request when
  no byte arrives for 300 s (also before the first byte) and sends it again. The
  *headless retry deadline* ends the turn when the model has not answered within
  300 s, across those retries. An unreachable or very slow endpoint therefore ends
  the turn after 300 s as `agent_timeout`, which is not retried. For a slow
  endpoint (for example high effort with a long time to first token), set
  `agent.response_timeout` (seconds); it raises both limits. A `turn_timeout`
  below the limit fires first. A `GROK_HEADLESS_RETRY_DEADLINE_SECS` exported on
  the host never reaches the CLI: only `response_timeout` sets it.
- **One side call gets a 404.** The CLI sends a session-title request to its own
  default title model. On a custom endpoint that model does not exist, so the call
  fails with no spend and no effect on the token totals.
- **Parallel sub-agents are unattributed** (see Telemetry).
- **A hooks warning in Docker.** In a container whose workspace belongs to another
  uid, the CLI logs `Hooks loaded with 1 error` (git `safe.directory`). Project
  hooks are then skipped. The run is not affected.
- **grok is not in the default Docker image.** `make docker-image-grok` adds it.
  That build fetches the pinned binary from `x.ai/cli`, not from a package
  registry, and checks its SHA-256. If x.ai removes or replaces that version, or
  is down, only that build fails.
- **A process the agent starts in the background can outlive a clean turn.**
  grok runs each shell command in its own session. On a timeout, a stop or a
  kill, coder_eval kills the CLI's whole process tree, tool shells included. But
  when the CLI exits by itself, a process that a tool shell left running (for
  example `server &`) is no longer connected to the CLI and is not found. Under
  `driver: docker` the container removes it.
- **Project rules are loaded.** An `AGENTS.md` or `CLAUDE.md` at the sandbox's git
  root is read, as Claude Code reads a sandbox `CLAUDE.md`.

## References

- [Grok Build](https://x.ai/cli) · [docs](https://docs.x.ai/build/overview)
- [Run-Limit Parity](HARNESS_PARITY.md)
- [Extending Coder Eval](../EXTENDING.md) — the agent plugin SPI
- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md)
