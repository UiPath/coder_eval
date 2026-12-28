---
description: >-
  Run OpenCode, the open-source terminal coding agent, as the agent under
  evaluation in Coder Eval: setup, provider authentication, model selection,
  permissions, and how its event stream maps to the records.
---

# Running OpenCode in Coder Eval

## Overview

[OpenCode](https://opencode.ai) is an open-source terminal coding agent. Coder Eval runs it
**non-interactively**, one process per turn:

```bash
opencode run --format json -m <provider/model> --dir <workspace> [--variant <v>] --pure --auto \
  [--session <id>] -- "<prompt>"
```

`--format json` writes **newline-delimited JSON events** on stdout, one event per line. The
runner stores each line in `stream.jsonl`, and the [harness](../GLOSSARY.md#harness) decodes the lines into the
[trajectory](../GLOSSARY.md#trajectory), as for every other agent.

OpenCode is model-agnostic, so it is a cheap way to evaluate many open-weight models (DeepSeek,
Kimi, GLM and others) through one agent.

## Setup

### 1. Install the OpenCode CLI

OpenCode is a **Node** CLI, not a Python package:

```bash
npm install -g opencode-ai
opencode --version
```

The harness package `coder_eval_opencode` is the `[opencode]` extra
(`uv tool install 'coder-eval[opencode]'`) and has no third-party Python dependency. The contract
accepts OpenCode 1.18.0 and later (see
[Run-Limit Parity](HARNESS_PARITY.md#how-each-harness-reports)). Under `driver: docker`, the
framework image supplies a pinned CLI, 1.19.6. Use 1.19.6 or later on the host too: 1.18.30 never
sends a retry whose waits pass about 9 s, so a 429 or a 5xx in a turn ends as a 120 s stall.

OpenCode installs the npm package `@opencode-ai/plugin` (about 60 MB) into `~/.config/opencode` when
it is not there, and a model request of the turn can wait about a minute for it. The framework image
has the package. On the host, the first run installs it.

> The `opencode-ai` package on **PyPI** is an HTTP client for `opencode serve`. This harness
> does not use it.

### 2. Authentication

OpenCode finds credentials itself, per provider. Either log in once:

```bash
opencode auth login
```

or export the provider's key. Under `driver: tempdir` the agent's environment is the host's, so
the CLI reads it there:

```bash
export OPENROUTER_API_KEY="sk-or-..."   # OpenRouter (any model)
```

`--backend` (or `API_BACKEND`) does not route OpenCode's model calls, and the plan records no agent
route. The judge and simulator routes are still resolved as for any task (see
[API Routing](../USER_GUIDE.md#api-routing--benchmarking)).

To see what a model id resolves to:

```bash
opencode models | grep <model>
```

## Usage

### Command line

```bash
coder-eval run tasks/opencode_smoke_test.yaml
coder-eval run tasks/my_task.yaml -D agent.type=opencode -D agent.model=openrouter/z-ai/glm-5.3-flash
```

### Task definition (YAML)

```yaml
agent:
  type: "opencode"
  model: "openrouter/z-ai/glm-5.3-flash"   # provider/model, as `opencode models` prints it
  permission_mode: "bypassPermissions"
  variant: "high"   # optional: provider reasoning effort
  pure: true        # optional (the default): run with --pure, no host plugins
```

The fields that every harness accepts are in
[`BaseAgentConfig`](../TASK_REFERENCE.md#baseagentconfig). OpenCode adds two fields of its own,
`variant` and `pure`.

### Model selection

`agent.model` goes to `-m` as written, so it must be OpenCode's `provider/model` form. The
provider prefix selects the credential. For example, `openrouter/z-ai/glm-5.3-flash` uses
OpenRouter and `OPENROUTER_API_KEY`.

OpenCode speaks OpenRouter natively, so it does **not** need the LiteLLM proxy.

### `variant`

The provider's reasoning effort, passed as `--variant` (for example `minimal`, `high`, `max`;
the values depend on the provider). When it is not set, the launch passes no `--variant`, and
the provider default applies.

### `pure`

`true` by default. It passes `--pure`, so the run does not load the host's OpenCode plugins.
This is the same reason as Claude Code's `setting_sources: []`. Set `false` to load host
plugins. `--pure` skips external plugins only; it does not skip configured skill paths, so
skills still work.

<a id="plugins--skill-injection"></a>

### Skills

A `plugins:` entry names a plugin root or a bare skills directory:

```yaml
agent:
  plugins:
    - type: "local"
      path: "$SKILLS_REPO_PATH"
```

`plan` refuses an unset variable, a missing directory, or a path with no `SKILL.md`. The builder
copies the skill directories into the environment. OpenCode loads skills from `skills.paths` in
its config, so the launch puts the staged `skills` directory there. Only skills reach OpenCode:
a plugin's agents, hooks, commands and MCP servers do not.

## How the launch configures OpenCode

The launch writes one JSON config layer into `OPENCODE_CONFIG_CONTENT`, which OpenCode applies
last. It holds up to three things: `skills.paths`, `instructions` and `permission`. The launch
does **not** merge an `OPENCODE_CONFIG_CONTENT` that the host set: a launch never reads the
host's environment.

- **`system_prompt`** is written to a file under the agent's HOME and listed in `instructions`.
  OpenCode appends it to its own system messages (semantics `append`). On tempdir that HOME is
  yours, so the file is `~/.coder_eval/opencode/system_prompt.md`, and parallel runs with
  different prompts write the same file.
- **Every run passes `--auto`.** It approves each permission that is not denied. Without it,
  OpenCode waits for an interactive approval, and the turn runs to its timeout.

## Permissions

The contract and the tool names are in
[Run-Limit Parity](HARNESS_PARITY.md#what-each-harness-honours). OpenCode accepts
`permission_mode: plan` and `bypassPermissions`. `default` and `acceptEdits` have no OpenCode
meaning: `plan` warns and ignores them, and `plan --strict` refuses them. A task that sets no `permission_mode` runs with
`bypassPermissions`.

The uniform fields become OpenCode `permission` rules:

| Field | `permission` rules |
| --- | --- |
| `allowed_tools` | `"*": "deny"`, `"allow"` for `external_directory` and `doom_loop`, then `"allow"` for each mapped key |
| `disallowed_tools` | `"deny"` for each mapped key |
| `permission_mode: plan` | `"deny"` for the Write, Edit and Bash equivalents (read-only) |
| `permission_mode: bypassPermissions` | no rule; `--auto` approves every permitted tool |

The deny rules come last, and OpenCode applies the last rule that matches, so a deny always
wins. Canonical names map to permission keys through the tool map. OpenCode's keys are coarser
than its tools: `edit` governs `write`, `edit`, `patch`, `multiedit` and `apply_patch`, so
`Write` and `Edit` restrict together. A canonical name with no OpenCode tool restricts nothing.

## Telemetry

| OpenCode event | Becomes |
| --- | --- |
| `step_start` | the start of one generation |
| `text` | reply text |
| `tool_use` | one tool call, started and ended (the event arrives when the tool completes) |
| `step_finish` | the end of the generation, with its tokens and, for some providers, its cost |
| `error` | a harness error: `agent_auth_error` for a provider auth error, `agent_context_limit` for a prompt that the model's context window cannot hold, else the kind of the HTTP status in `error.data.statusCode` (`agent_auth_error` for 401 and 403, `agent_billing_error` for 402, `agent_rate_limit` for 429), else `agent_crash` |

Timing uses the CLI's own clock (`timing_basis: cli_epoch_ms`): each event's `timestamp` (epoch
milliseconds) bounds the generation windows, and a tool's `state.time.start` and `.end` give its
span. The CLI runs with stdin on `/dev/null`, because it reads a non-TTY stdin to the end before
it writes anything.

**Tokens** come from `step_finish.tokens`. Two conventions for `tokens.input` exist, and the
step's own `total` decides which one a step uses:

- **flat** (what the current CLI writes): `input` is already the fresh slice, and
  `total = input + output + reasoning + cache.read + cache.write`;
- **nested** (the OpenAI `prompt_tokens` convention): the cached tokens are inside `input`, so
  the fresh slice is `input - cache.read - cache.write`. It is unmeasured when a cache bucket is
  missing or the cache buckets are larger than `input`.

Reasoning tokens count as output, and they stay visible as `reasoning`. A step whose
`step_finish` carries no `tokens` object measured nothing, and a bucket that the object omits is
unmeasured. The reducer refuses a step whose `input` or `output` is unmeasured, so a turn that
reported no token telemetry is a crashed turn, not a clean empty success. Because `output` is
`output + reasoning`, a step that omits `reasoning` is refused too. On a flat step, an omitted
cache bucket is unmeasured and does not crash the turn. A step reads as nested only when a
measured cache bucket is not zero: when the measured buckets are zero, the step reads as flat even
if one bucket is omitted. On a nested step that omits a cache bucket, the fresh slice is
unmeasured, so the reducer refuses the step.

**Cost.** OpenCode reports a cost on `step_finish` for some providers, and the record keeps it.
The contract does not promise a cost (`reports_cost: no`), so a `run_limits.max_usd` task needs
a model that the rate card prices.

**Tool names and arguments** map to the canonical vocabulary: `bash` → `Bash`, `read` → `Read`,
`write` → `Write`, `edit`/`patch`/`multiedit` → `Edit`, `apply_patch` → `Write`, `skill` →
`Skill`, and so on. The file-path argument (`path` or `filePath`) becomes `file_path`, and
`oldString`/`newString`/`replaceAll` become `old_string`/`new_string`/`replace_all`. One
`command_executed` [criterion](../GLOSSARY.md#criterion) therefore scores the same on Claude Code, Codex and OpenCode.

> **The tool set depends on the model.** A GPT-family model edits with `apply_patch`, where
> DeepSeek uses `write` and `edit`. Its argument is a patch text, not a file path, so a
> `command_pattern` written against `file_path` does not match it. With `tool_name` unset, a
> `command_pattern` searches no Write or Edit parameter at all. Assert on `tool_name` alone,
> or on the file with `file_exists` or `file_contains`.

**Sessions.** The first `sessionID` in the stream is the [replicate](../GLOSSARY.md#replicate)'s session. A later turn
passes `--session <id>`, so a dialog continues in the same OpenCode session.

## Running in Docker

OpenCode **works under `--driver docker`**. The framework image has a pinned OpenCode CLI, and
the agent's launch carries `OPENROUTER_API_KEY` from the host, with no `env_passthrough` entry:

```bash
export OPENROUTER_API_KEY="sk-or-..."
coder-eval run tasks/opencode_smoke_test.yaml --driver docker
```

The container does not get the credential file of `opencode auth login`. For another
provider, forward its key with `sandbox.docker.env_passthrough_extra` (see
[Docker Isolation](../DOCKER_ISOLATION.md#authentication)). Use the docker driver for untrusted
runs: the container is the boundary, not the tool restrictions.

## Known limitations

- **Tool restrictions are not a boundary.** They limit which tools the model can call, not what
  a permitted `bash` call can do. Use the [docker driver](../DOCKER_ISOLATION.md) for untrusted
  runs.
- **The tool-call cap can overshoot.** A `tool_use` event arrives when the tool completes, so
  OpenCode reports no boundary between calls. The runner latches the cap on the Nth resolved
  call, and calls that the CLI finished before the process stopped count too.
- **No sub-agent attribution.** OpenCode's stream does not expose nested generations, so tokens
  cannot be grouped per sub-agent.
- **File-based login does not reach a container.** Under `driver: docker`, `OPENROUTER_API_KEY`
  reaches the agent by default. A provider that `opencode auth login` authenticates through a file
  does not work there. Add another provider's key with `sandbox.docker.env_passthrough_extra`; a
  coder-eval credential such as `ANTHROPIC_API_KEY` does not reach OpenCode.

## Troubleshooting

**`No endpoints available matching your guardrail restrictions and data policy`**: an
OpenRouter *account* setting, not a Coder Eval problem. Your account's privacy or guardrail
settings exclude every provider of the model. Change them at
[openrouter.ai/settings/privacy](https://openrouter.ai/settings/privacy).

**A turn crashes with no token telemetry.** The CLI ended the turn, but no step carried usable
token counts. Look at the raw lines in the replicate's `stream.jsonl`:

- when no event type is one of those in the table above, an OpenCode upgrade renamed them, and
  the harness needs an update;
- when `step_finish` events carry no `tokens` object, the provider or the auth mode leaves usage
  out;
- when a `tokens` object omits `input`, `output` or `reasoning`, the error reads `sent a
  generation with output=None` (or `uncached_input=None`): the provider reports a partial usage
  object;
- when a nested step has a cache bucket that is not zero and omits the other, or its cache buckets
  are larger than `input`, the error reads `uncached_input=None`: the fresh slice is unmeasured.

## References

- [OpenCode docs](https://opencode.ai/docs/) and the [CLI reference](https://opencode.ai/docs/cli/)
- [Extending Coder Eval](../EXTENDING.md): how a harness registers through the SPI.
- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md)
