---
description: >-
  Run Grok Build, xAI's grok coding-agent CLI, as the agent under evaluation in
  Coder Eval — installation, the xAI, Azure Foundry and AWS Bedrock endpoints,
  the API backend, reasoning effort, the enforced and unenforced config fields, telemetry, and Docker.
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
Azure Foundry and AWS Bedrock.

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

### 3. Which key may go to which endpoint

`api_key_env` and `base_url` come from the task file, from `-D`, or (for
`evaluate <run_dir>` and `--resume`) from a recorded config. A task that you did
not write could otherwise send any host variable to a host that it chooses. Thus
the agent sends a key only to an endpoint that is paired with it. Two pairs are
built in:

| `api_key_env` | Allowed `base_url` |
|---|---|
| `XAI_API_KEY` | unset, or `https://api.x.ai/...` |
| `AWS_BEARER_TOKEN_BEDROCK` | `https://` on a Bedrock host (see [AWS Bedrock](#aws-bedrock)) |

With no `base_url`, only `XAI_API_KEY` is allowed. Every other pair, Azure
Foundry included, must be listed by the operator in the host variable
`CODER_EVAL_GROK_ENDPOINTS`:

```bash
export CODER_EVAL_GROK_ENDPOINTS="myres.openai.azure.com=AZURE_FOUNDRY_KEY,openrouter.ai=OPENROUTER_API_KEY"
```

- The value is a comma-separated list of `host=KEY_VAR` or `host:port=KEY_VAR`
  entries. A bare host means `https://` on port 443 only. Plain `http://` or
  another port needs an explicit port (`gateway.local:8080=GW_KEY`, or
  `gateway.local:80=GW_KEY` for `http://gateway.local`). An entry with an explicit
  port allows `http://` and `https://` on that port.
- The host is compared exactly (case-insensitive) with the `base_url` host and
  port. There are no wildcards: list each Azure resource by its own name.
- Each host has one key variable. A malformed entry, or a host that is listed two
  times, stops every grok-build task with an error. The error gives the position
  of the entry (for example `entry 2`), never its text, because the entry can
  contain a key value by mistake.
- It is not a config field. A task file, a variant, `-D` and a recorded config
  cannot set it. Only the environment of the process that runs `coder-eval`
  (or its `.env`) sets it. List a host only if you trust it with that key.

A pair that is not allowed fails before the task starts, on every driver, with an
`agent_config_error` that names the variable and the host (never the key value).
Under `driver: docker` the key is then not forwarded into the container, and
under `network: llm_only` the host is not allowlisted.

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

An Azure host is not a built-in pair: anybody can create an Azure resource. List
your resource on the host before you run (see
[Which key may go to which endpoint](#3-which-key-may-go-to-which-endpoint)):

```bash
export CODER_EVAL_GROK_ENDPOINTS="<resource>.openai.azure.com=AZURE_FOUNDRY_KEY"
```

- Do not append `/chat/completions` or `/responses`: the CLI adds the path itself,
  and the config rejects a `base_url` that ends with one of them, or that has a
  query string.
- Foundry accepts the key as `Authorization: Bearer`, which is what the CLI sends.
- Foundry's `grok-4.7` accepts the effort tiers `minimal`, `low`, `medium`,
  `high` and `xhigh`. It rejects `none` and `max` with HTTP 400.
- Keep the default API backend (`chat_completions`). See
  [API backend](#api-backend).
- The agent knows a host as Azure when it is
  `<name>.openai.azure.com`, `<name>.services.ai.azure.com` or
  `<name>.cognitiveservices.azure.com`, or the same name under `azure.us` or
  `azure.cn`. Token counting and the API backend warning use this list. It does
  not allow a key: only `CODER_EVAL_GROK_ENDPOINTS` does.

## AWS Bedrock

Bedrock serves Grok 4.7 on its OpenAI-compatible endpoint. The model id is
`us.xai.grok-4.7`, and the key is a Bedrock API key (bearer token).
`AWS_BEARER_TOKEN_BEDROCK` to a Bedrock host is a built-in pair, so
`CODER_EVAL_GROK_ENDPOINTS` is not necessary:

```bash
uv run coder-eval run tasks/my_task.yaml --type grok-build \
  -D agent.base_url=https://bedrock-runtime.us-east-2.amazonaws.com/openai/v1 \
  -D agent.api_key_env=AWS_BEARER_TOKEN_BEDROCK \
  -D agent.model=us.xai.grok-4.7 \
  -D agent.response_timeout=1200 \
  -D run_limits.turn_timeout=1800 -D run_limits.task_timeout=3600
```

On a Bedrock host (`bedrock-runtime.<region>.amazonaws.com`, its `-fips` form, or
`bedrock-mantle.<region>.api.aws`) the agent sets `api_backend = "responses"` and
`reasoning_summary = "none"` unless you set them. The reasons:

- Chat Completions on Bedrock rejects an image inside a tool result with HTTP 400,
  so the first screenshot or image read ends the turn. The Responses API accepts
  images in a tool result.
- On the Responses API the CLI sends the model's encrypted reasoning back on
  every step, so the model reasons on each step. Chat Completions carries no
  reasoning between steps.
- `reasoning_summary = "none"` only omits the field. `bedrock-runtime` accepts a
  summary, but `bedrock-mantle` rejects one.

`-D agent.api_backend=responses` is the explicit equivalent: on a Bedrock host,
an unset `reasoning_summary` is `none` with it too. To opt out, set `-D agent.api_backend=chat_completions`. Other hosts
in front of Bedrock (a trailing-dot host name, China regions, PrivateLink
endpoints) are not detected: set `api_backend` yourself.

**Timeouts.** With reasoning on every step, responses of 30k to 55k tokens are
common, and Bedrock can send no byte while the model reasons. In one benchmark,
`response_timeout=1200` worked and the CLI's 300 s default killed 3 of 95 runs.
Raise `run_limits.turn_timeout` and `run_limits.task_timeout` too: their defaults
(300 s and 600 s) end the turn first.

## Usage

### Command line

```bash
CODER_EVAL_GROK_ENDPOINTS="<resource>.openai.azure.com=AZURE_FOUNDRY_KEY" \
uv run coder-eval run tasks/grok_build_smoke_test.yaml \
  -D agent.base_url=https://<resource>.openai.azure.com/openai/v1 \
  -D agent.api_key_env=AZURE_FOUNDRY_KEY
uv run coder-eval run tasks/my_task.yaml --type grok-build -D agent.model=grok-4.7
```

### Other OpenAI-compatible gateways

Any other endpoint works when the operator lists it with its key variable:

```bash
export CODER_EVAL_GROK_ENDPOINTS="openrouter.ai=OPENROUTER_API_KEY"
uv run coder-eval run tasks/my_task.yaml --type grok-build \
  -D agent.base_url=https://openrouter.ai/api/v1 \
  -D agent.api_key_env=OPENROUTER_API_KEY -D agent.model=x-ai/grok-4.7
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

With no `base_url`, the CLI uses xAI's own endpoint with `XAI_API_KEY`, and
`api_key_env` must be `XAI_API_KEY`. This route is supported in code but was not
verified live.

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

### API backend

`api_backend` selects the API format the CLI uses for the model. It is written
on the model's entry in the generated config, so `model` must be set.

| Value | API | Status |
|---|---|---|
| `chat_completions` | `POST <base_url>/chat/completions` | the CLI's default; verified on Azure Foundry; on Bedrock it fails on the first image in a tool result |
| `responses` | `POST <base_url>/responses` | the default on Bedrock hosts; verified on Bedrock |

The CLI also has an Anthropic Messages backend. The config does not accept it:
no tested endpoint serves Grok over it, and the agent cannot send Anthropic's
`x-api-key` header.

Unset means `responses` on a Bedrock host (see [AWS Bedrock](#aws-bedrock)) and
the CLI's default `chat_completions` everywhere else (nothing is written).
`environment_info.grok_api_backend` records the backend used, and
`environment_info.grok_reasoning_summary` the summary written (when one is).

`reasoning_summary` (`none`, `auto`, `concise`, `detailed`) applies to the
Responses API only. `none` omits the field; unset means `none` on the Responses
API at a Bedrock host, else the CLI's default (`concise`). A `reasoning_summary` with any other
effective backend fails at `start()` with `agent_config_error`. The check runs on
the final config, so a task can set `reasoning_summary` and the command line can
set `-D agent.api_backend=responses`.

On Azure Foundry keep `chat_completions`. Foundry's Responses API drops images in
tool results without an error, returns no reasoning to carry between steps, and
rejects a summary (HTTP 400 unless `reasoning_summary=none`). The agent logs a
warning when `api_backend` is `responses` on a Foundry host.

### Enforced config fields

| Field | How |
|---|---|
| `model` | `-m <model>`, plus the generated model entry when `base_url` is set |
| `base_url` / `api_key_env` | the generated model entry (`base_url`, `env_key`) |
| `sdk_options.effort` | `--reasoning-effort <tier>` |
| `system_prompt` | `--rules <text>` (appended, semantics `append`) |
| `permission_mode` | `--permission-mode plan` for `plan`; `--always-approve` otherwise |
| `context_window` | `context_window` on the generated model entry |
| `api_backend` | `api_backend` on the generated model entry (`responses` by default on Bedrock hosts) |
| `reasoning_summary` | `reasoning_summary` on the generated model entry |
| `plugins` | each resolved skills dir is listed in the config's `[skills] paths` |
| `max_turns` (run limit) | `--max-turns N` |
| `response_timeout` | `[models] inference_idle_timeout_secs` in the generated config, and the env var `GROK_HEADLESS_RETRY_DEADLINE_SECS` |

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
  cache buckets. `reasoning_tokens` bill at the output rate and stay visible as
  `reasoning_tokens` per message. The CLI passes the provider's numbers through,
  and providers count reasoning differently. Chat Completions at xAI's endpoint
  and at an Azure host (see [Azure Foundry](#azure-foundry)) reports reasoning
  apart from output, so the agent adds it to `output_tokens`. Bedrock, any
  Responses endpoint and other hosts count it inside output, so the agent does
  not add it. A line whose reasoning is larger than its output proves that the
  endpoint reports them apart: the agent then adds reasoning for the whole turn
  (the earlier lines' reasoning goes into the turn total as one amount) and logs
  a warning. The next turn starts again from the host rule.
  `environment_info.grok_api_backend` and `grok_base_url_host` record the inputs
  of this rule. The turn total is `end.usage` when the stream reports a complete
  one, else the sum of the lines. Summing the buckets across
  `TurnRecord.messages` equals `token_usage`.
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
it is not retried.

The docker driver forwards the variable that `agent.api_key_env` names only when
its pair is allowed (see
[Which key may go to which endpoint](#3-which-key-may-go-to-which-endpoint)), so
a Foundry or Bedrock key reaches the container with no `env_passthrough_extra`,
and other agents' containers do not get it. The host checks the pair before it
builds the image, and a refused pair starts no container.

The container also receives `CODER_EVAL_GROK_ENDPOINTS` with the host's value
(empty when unset), so the in-container `start()` makes the same decision. The
driver sets this value explicitly, so an `ENV` line in a task Dockerfile cannot
change it, and an `env_passthrough_extra` entry can only forward the host's own
value.

A name in `env_passthrough` or `env_passthrough_extra` is still forwarded
because the task asks for it, but the agent does not send it to a host unless the
pair is allowed. The pairing check does not make a container a boundary: under
`network: bridge` the agent's own tools can read every forwarded variable, and a
task image can replace the agent code. `network: llm_only` limits where they can
send it. The consent prompt of `evaluate <run_dir>` names the agent's key variable
and its endpoint when the pair is allowed.

```bash
export AZURE_FOUNDRY_KEY="..."
export CODER_EVAL_GROK_ENDPOINTS="<resource>.openai.azure.com=AZURE_FOUNDRY_KEY"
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
  the host never reaches the CLI: only `response_timeout` sets it. For Bedrock
  values, see [AWS Bedrock](#aws-bedrock).
- **Unknown gateways are assumed to count reasoning inside output.** A gateway
  that relays xAI's Chat Completions format, on a host that is not xAI or Azure,
  reports reasoning apart, so its output is under-counted until a line's
  reasoning is larger than its output.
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
