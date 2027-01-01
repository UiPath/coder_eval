---
description: >-
  Run Grok Build, xAI's grok coding-agent CLI, as the agent under evaluation in
  Coder Eval: setup, the direct, Bedrock and LiteLLM routes, model selection,
  permissions, and how its event stream maps to the records.
---

# Running Grok Build in Coder Eval

## Overview

[Grok Build](https://x.ai/cli) is xAI's terminal coding agent, the `grok` CLI (one binary).
Coder Eval runs it **non-interactively**, one process per turn:

```bash
grok --prompt-file <GROK_HOME>/prompt.md --verbatim --output-format streaming-json \
  --cwd <workspace> --trust --model=<model> [--reasoning-effort <effort>] \
  [--rules=<system prompt>] [<tool flags>] (--always-approve | --permission-mode plan) \
  [--resume=<session>]
```

The model, the system prompt and the session are attached to their flag with `=`. grok reads a
separate value that starts with `-` (for example a system prompt that is a YAML bullet list) as a
flag, and then exits with code 2.

`--output-format streaming-json` writes **newline-delimited JSON events** on stdout, one event per
line. The runner stores each line in `stream.jsonl`, and the [harness](../GLOSSARY.md#harness)
decodes the lines into the [trajectory](../GLOSSARY.md#trajectory), as for every other agent.

grok speaks the OpenAI API formats. The harness sends it to one of three routes: the **direct
route** (an OpenAI-compatible endpoint that you name), the **Bedrock route** (`--backend bedrock`)
or the **LiteLLM route** (`--backend litellm`). The tested endpoints are Azure AI Foundry, with
`grok-4-1-fast-reasoning` and `grok-4.7`, Bedrock, with `grok-4.7`, and the LiteLLM proxy, with
`z-ai/glm-5.3-flash`.

## Setup

### 1. Install the grok CLI

grok is one binary that x.ai publishes per version, operating system and architecture:

```bash
curl -fsSL https://x.ai/cli/grok-1.0.112-linux-x86_64.gz | gzip -dc > ~/.local/bin/grok
chmod +x ~/.local/bin/grok
grok --version     # grok 1.0.112 (…)
```

The other builds are `linux-aarch64` and `macos-aarch64`. The harness package `coder_eval_grok` is
the `[grok-build]` extra (`uv tool install 'coder-eval[grok-build]'`) and has no third-party
Python dependency. The contract accepts grok 1.0.112 and later (see
[Run-Limit Parity](HARNESS_PARITY.md#how-each-harness-reports)).

> A community project also installs a command named `grok`. It is a different tool. Make sure
> that `grok --version` prints `grok <version> (<commit>)`.

### 2. Choose an endpoint

grok reads its key only from the variable that its config names, and the harness writes that
config. Thus you set two values, not a grok login:

- `GROK_BASE_URL`: the OpenAI-compatible endpoint of the direct route. The default is
  `https://api.x.ai/v1`.
- `GROK_API_KEY`: the key for that endpoint.

Put them in `.env` or in the environment. A task cannot set the endpoint: a stored task file must
not choose the host that gets your key. The direct route uses the Chat Completions API. grok saves
the URL in its `config.toml`, and it adds the API path itself. Thus `plan` refuses a
`GROK_BASE_URL` that is not an http(s) URL with a host, that has a malformed host or port (port 0
included), that carries a user name, a password, a query or a fragment, or whose path ends in
`/chat/completions` or `/responses` (with or without a trailing `/`).

#### Azure AI Foundry (tested)

```bash
GROK_BASE_URL=https://<resource>.openai.azure.com/openai/v1
GROK_API_KEY=<the Azure key>
```

Set `agent.model` to the deployment name, for example `grok-4.7`. Do not add
`/chat/completions` to the URL: grok adds the path.

#### AWS Bedrock (tested)

The Bedrock route is `--backend bedrock` (or `API_BACKEND=bedrock`):

```bash
API_BACKEND=bedrock
AWS_BEARER_TOKEN_BEDROCK=<a Bedrock API key>
AWS_REGION=us-east-1
BEDROCK_MODEL=us.anthropic.claude-haiku-5-5
```

grok calls `https://bedrock-runtime.<AWS_REGION>.amazonaws.com/openai/v1` with the Responses API,
and the launch gives it the token. grok does not read `GROK_BASE_URL`, `GROK_API_KEY` or
`BEDROCK_MODEL` on this route. The route check needs `BEDROCK_MODEL` all the same, because the
Bedrock settings of the run are checked as one set. Set it to a Claude model, because grading reads
it:

- With no `BEDROCK_SMALL_MODEL`, it is the small model of the judge route. An `agent_judge` runs
  Claude Code on that route, and Claude Code gets this model as `ANTHROPIC_SMALL_FAST_MODEL`.
- A task whose `checker_context.api_route.route` is `bedrock` and that names no model uses it as
  the judge model.

The default model of an `llm_judge` and the model of the dialog simulator do not come from
`BEDROCK_MODEL`.

The model of grok comes from `agent.model`: the harness adds the `xai.` qualifier and then the
inference profile of the region, so `grok-4.7` becomes `us.xai.grok-4.7` in `us-east-1` and
`eu.xai.grok-4.7` in `eu-north-1`. A model id that already starts with `xai.` gets no second `xai.`,
but it still gets the region's profile (`xai.grok-4.7` becomes `us.xai.grok-4.7`). A model id with
a region prefix is not changed.

#### LiteLLM proxy (tested)

The LiteLLM route is `--backend litellm` (or `API_BACKEND=litellm`). Start the proxy with
`tools/litellm_proxy/start-litellm.sh`. The proxy calls the model below through OpenRouter, so it
needs `OPENROUTER_API_KEY` too. Then set:

```bash
API_BACKEND=litellm
LITELLM_BASE_URL=http://localhost:4000
LITELLM_AUTH_TOKEN=<the proxy's master key>
LITELLM_MODEL=z-ai/glm-5.3-flash
LITELLM_COST_LOG=<the cost log path of the proxy>
```

`LITELLM_BASE_URL` is the proxy root: the harness adds `/v1`, and grok calls the proxy's
Chat Completions API. The launch gives grok the key in `LITELLM_AUTH_TOKEN`. The model is
`agent.model`, else `LITELLM_MODEL`, and it must be a model that the proxy serves; it goes to the
proxy as written. grok does not read `GROK_BASE_URL` or `GROK_API_KEY` on this route. grok saves
the URL in its `config.toml`, so `plan` refuses a `LITELLM_BASE_URL` that carries a user name, a
password, a query or a fragment.

To serve an Atlas Cloud model instead, put `ATLASCLOUD_API_KEY` in the proxy's environment
(a key from [the Atlas Cloud console](https://console.atlascloud.ai/api-keys))
and set `LITELLM_MODEL=atlascloud/qwen/qwen3.5-flash`. That route returns no per-call cost and the
rate card has no entry for this model, so its cost is recorded as unmeasured and a task with
`run_limits.max_usd` is refused (register a rate with `register_pricing` to price it).

Each model call sends the `x-ce-cost` header, so the run joins the proxy's real bill of each call
from `LITELLM_COST_LOG` (the same path as the proxy's). grok's two session-title requests ask the
proxy for `grok-4.6`, and they do not send the header. The shipped proxy config
(`tools/litellm_proxy/litellm-config.yaml`) does not serve `grok-4.6`, so they fail with no bill,
and the recorded cost is the whole bill. A proxy config with a wildcard route serves and bills
them, and the join does not see these bills, so the recorded cost is less than the proxy's bill.

#### OpenRouter (supported, not tested)

```bash
GROK_BASE_URL=https://openrouter.ai/api/v1
GROK_API_KEY=<the OpenRouter key>
```

Set `agent.model` to OpenRouter's id, `x-ai/grok-4.7`. The account's guardrail settings must
allow an xAI model.

#### xAI (supported, not tested)

```bash
# GROK_BASE_URL is unset: the default is https://api.x.ai/v1
GROK_API_KEY=<the xAI key>
```

Set `agent.model` to `grok-4.7`.

## Usage

### Command line

```bash
coder-eval run tasks/grok_build_smoke_test.yaml
coder-eval run tasks/my_task.yaml --type grok-build --model grok-4.7
coder-eval run tasks/grok_build_smoke_test.yaml --backend bedrock
```

### Task definition (YAML)

```yaml
agent:
  type: "grok-build"
  model: "grok-4.7"          # required
  permission_mode: "bypassPermissions"
  effort: "high"             # optional: --reasoning-effort
```

The fields that every harness accepts are in
[`BaseAgentConfig`](../TASK_REFERENCE.md#baseagentconfig). Grok Build adds one field of its own,
`effort`.

### Model selection

`agent.model` is required off the LiteLLM route: `plan` refuses a `grok-build` task without it.
On the LiteLLM route, `LITELLM_MODEL` is the model when the task sets none. On the direct and the
LiteLLM routes the id goes to the endpoint as written, so it is the name that the endpoint knows (an
Azure deployment name, the xAI model id, the OpenRouter id or a model of the proxy). On the Bedrock
route the harness qualifies it, as [AWS Bedrock](#aws-bedrock-tested) says.

### `effort`

The reasoning effort, passed as `--reasoning-effort`. The values are `none`, `minimal`, `low`,
`medium`, `high`, `xhigh` and `max`; a model can accept fewer. With `effort` set, the model entry
in grok's config also declares that one tier, because grok sends an effort only for a model that
declares it. When `effort` is not set, the launch passes no flag, and the model default applies.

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
copies the skill directories into the environment, and the launch lists the staged `skills`
directory in `[skills] paths` of grok's config. Only skills reach grok: a plugin's agents, hooks,
commands and MCP servers do not.

## How the launch configures grok

- **One `GROK_HOME` per [replicate](../GLOSSARY.md#replicate).** Each harness instance makes a
  folder `.coder_eval/grok/<id>` under the agent's HOME, and the launch sets `GROK_HOME` to it.
  grok keeps its config, sessions and logs there. On tempdir that HOME is yours, so the folder is
  `~/.coder_eval/grok/<id>`. Two replicates never share a folder.
- **Each turn uploads two files** into that folder: `config.toml` and `prompt.md`. grok reads the
  prompt from the file (`--prompt-file`) as written (`--verbatim`), and it reads no stdin.
- **`config.toml`** turns off the auto-update, telemetry, xAI's backend tools (the web tools
  included) and the other side features. It also stops grok from reading the agents, hooks, MCP
  servers, rules and skills of Claude Code and Cursor, and the hooks and skills of Codex. It holds one model entry, with the
  endpoint, the name of the key variable and the API format, and the skills paths. On the LiteLLM
  route the model entry also holds the cost tag (the run id, the task id, the turn, the attempt
  and a nonce) as the `x-ce-cost` header in `extra_headers`.
- **The env** sets `GROK_DISABLE_AUTOUPDATER=1` and `GROK_MEMORY=0`. On the direct route the
  runner gives grok `GROK_API_KEY`; on the Bedrock route the launch gives it
  `AWS_BEARER_TOKEN_BEDROCK` from the settings, and on the LiteLLM route `LITELLM_AUTH_TOKEN`. No
  key is written to a file or put on the command line.
- **Every run passes `--trust`.** Without it grok does not load the workspace `AGENTS.md` and the
  project rules. Claude Code reads its project settings in the same way.
- **`system_prompt`** goes to `--rules=`. grok appends it to its own system prompt (semantics
  `append`).

## Permissions

The contract and the tool names are in
[Run-Limit Parity](HARNESS_PARITY.md#what-each-harness-honours). Grok Build accepts
`permission_mode: plan` and `bypassPermissions`. `default` and `acceptEdits` have no grok meaning:
`plan` warns and ignores them, and `plan --strict` refuses them. A task that sets no
`permission_mode` runs with `bypassPermissions`.

| Field | grok flags |
| --- | --- |
| `allowed_tools` | `--tools` with the mapped grok tools, less the denied ones |
| `disallowed_tools` | `--disallowed-tools` with the mapped grok tools |
| a denied `Bash` | also `--deny Bash` |
| both `Write` and `Edit` denied | also `--deny Edit` |
| `permission_mode: plan` | `--permission-mode plan`, and the Write, Edit and Bash equivalents denied as above |
| `permission_mode: bypassPermissions` | `--always-approve` |

grok's deny rules work by class. Its `bash` class holds every tool that runs a shell, `monitor`
included, so a denied `Bash` adds `--deny Bash`: a deny of the tool names alone lets the model run
a shell through `monitor`. Its `edit` class holds `write` and `search_replace`, so `--deny Edit`
is added only when both `Write` and `Edit` are denied. A task that denies only `Write` keeps
`search_replace`.

The canonical names map to grok's tools: `run_terminal_command` and `monitor` → `Bash`,
`read_file` → `Read`, `write` → `Write`, `search_replace` → `Edit`, `grep` → `Grep`, `list_dir`
→ `LS`, `todo_write` → `TodoWrite`, `spawn_subagent` and `workflow` → `Agent`,
`ask_user_question` → `AskUserQuestion`. `Glob`, `NotebookEdit`, `Skill`, `TaskCreate`, `TaskGet`,
`TaskList`, `TaskUpdate`, `ToolSearch`, `WebFetch` and `WebSearch` have no grok tool.

**An allowlist must keep one grok tool.** `--tools ""` gives grok every tool. Thus `plan` refuses
an `allowed_tools` list that maps to no grok tool after the denied names are removed: for
example `[]`, `[Glob]`, or `[Bash]` under `plan`.

## Telemetry

| grok event | Becomes |
| --- | --- |
| `available_commands` (the first) | the tools that grok lists |
| `thought` | the start of a generation; the thinking text is not recorded |
| `text` | reply text |
| `usage` | the tokens of the generation |
| `tool_call` | a tool call that starts, in the generation of the last `usage` |
| `tool_call_update` (`completed` or `failed`) | the end of that tool call |
| `end` | the session id, the model that served the turn, and the stop reason |
| `error` | a harness error, of the kind that its HTTP status gives |

**Timing.** grok stamps no line, so the runner's own clock bounds each window
(`timing_basis: turn_clock`). grok writes the tool calls of a generation after its `usage` line.
Thus a generation closes at the next `thought`, `text` or `usage` line of its thread, at the end of
the call that spawned its thread, at `end`, at `error` or at the end of the stream.

**Tokens** come from each `usage` line, one line per generation. `input_tokens` is the fresh
input, and the two cache buckets map as named. The reasoning convention is read from each line: a
line with a `signature` counts the reasoning inside `output_tokens`, and a line without one
reports it apart, so the decoder adds it to the output. The reasoning stays visible as
`reasoning`. A bucket that the line omits is unmeasured. The per-generation deltas are the usage of
the turn, and the decoder emits no separate turn total. The input and cache deltas add up to grok's
`end.usage`. The output deltas add up to `end.usage.output_tokens` only when each line has a
`signature`: on a line without one, the output delta also holds the reasoning tokens, and
`end.usage.output_tokens` does not.

**Cost.** grok reports no cost (`reports_cost: no`), so the rate card prices the turn. That price is
a floor (`complete: false`): the stream does not show the session-title requests (see Known
limitations). On the
LiteLLM route with `LITELLM_COST_LOG` set, the proxy's real bill prices each turn that the join
credits (see [LiteLLM proxy](#litellm-proxy-tested)); any other turn gets the rate card. The
`grok-build` package prices `grok-4.7` at the rate of the `xai.grok-4.7` Bedrock row, on every
endpoint. `us.xai.grok-4.7` and OpenRouter's `x-ai/grok-4.7` resolve to the same rate. The rate
card prices `grok-4-1-fast-reasoning` at the Azure AI Foundry global rate. A deployment with
another name is not priced, so its cost is unmeasured, and `plan` refuses a task
that sets `run_limits.max_usd` with that model.

**Tool calls.** The output of a call is the text that grok returns; a `write` returns a diff and
no text. A `failed` call whose text says `permission policy` is a denied call, and another failed
call is an error. A completed shell call with a non-zero exit code is an error (`exit code <n>`),
but a `grep` that exits 1 for no match is not. `read_file`'s `target_file` becomes `file_path`, and
`list_dir`'s `target_directory` becomes `path`.

**Sub-agents.** While exactly one foreground `spawn_subagent` call is open, the main agent waits
on it, so every `thought`, `text` and `usage` line books on the sub-agent's thread. A tool call
books on the thread of the last such line.

**Errors.** An `error` line whose message is `Internal error:` with a JSON body takes its kind from
the body's `http_status`: 401 and 403 are `agent_auth_error`, 402 is `agent_billing_error`, 429 is
`agent_rate_limit`, and every other status is `agent_crash`. A message with no such body (for
example `Not signed in`) is `agent_crash`. The kind never comes from the message text.

**Turns and sessions.** Only the stop reason `end_turn` is a completed turn; `refusal` is also
recorded as a refusal. A stream with no `end` line has no turn end, so the attempt reads as
truncated. `end.sessionId` is the replicate's session, and a later turn passes `--resume=<id>` in
the same `GROK_HOME`, so a dialog continues in the same grok session.

## Running in Docker

The framework image does **not** carry grok by default, because the binary comes from x.ai and not
from a package registry. Build an image with grok in it:

```bash
make docker-image INSTALL_GROK=1
```

`docker/Dockerfile` installs grok when its build arg `INSTALL_GROK` has a value that is not empty.
`make docker-image` gives that build arg only for `INSTALL_GROK=1`, so `make docker-image
INSTALL_GROK=0` builds no grok, but `docker build --build-arg INSTALL_GROK=0` installs it. The
Dockerfile downloads the pinned grok version and checks its SHA-256 for the architecture of the
build (x86_64 or aarch64). A different binary fails the build before it is installed. Without the
build arg the image has no `grok`, and a docker run refuses at the CLI version probe, before the
agent starts.

The launch carries `GROK_API_KEY` from the host, with no `env_passthrough` entry. On the Bedrock
route it carries `AWS_BEARER_TOKEN_BEDROCK`, and on the LiteLLM route `LITELLM_AUTH_TOKEN` and
the proxy URL that the container reaches. The container gets no grok file from the host HOME.

```bash
make docker-image INSTALL_GROK=1
coder-eval run tasks/grok_build_smoke_test.yaml --driver docker
```

Use the docker driver for untrusted runs: the container is the boundary, not the tool
restrictions (see [Docker Isolation](../DOCKER_ISOLATION.md)).

## Known limitations

- **Tool restrictions are not a boundary.** They limit which tools the model can call, not what
  a permitted shell call can do. Use the [docker driver](../DOCKER_ISOLATION.md) for untrusted
  runs.
- **On tempdir grok reads your Claude permission rules.** grok reads the permission rules of
  `~/.claude/settings.json` and of the project's `.claude/settings*.json`, and its config cannot
  turn that off. On tempdir the agent HOME is yours, so your rules apply. Under docker the
  container HOME has no such file.
- **The reasoning rule is exact only on the measured endpoints.** These are Azure AI Foundry with
  Chat Completions and Bedrock with the Responses API. An endpoint that counts the reasoning inside
  `output_tokens` and sends no `signature` over-counts the output by the reasoning tokens.
- **One rate for every endpoint.** `grok-4.7` is priced at the `xai.grok-4.7` Bedrock row on Azure
  AI Foundry and on xAI too. OpenRouter's per-request fee is not in the cost.
- **Some sub-agents book on the main thread.** With two or more foreground sub-agents open at the
  same time, with a background spawn and with a `workflow` run, no line names its sub-agent, so
  their lines book on the main thread (or on the one open foreground sub-agent). Their text joins
  the reply, and their generations count as main generations.
- **The spawning step follows its sub-agent.** The main generation that spawned a foreground
  sub-agent closes when that sub-agent ends, so the trajectory lists it after the sub-agent's
  steps.
- **grok's daemon route is not decoded.** Each measured run with the launch's config used grok's
  shell route. A stream of the daemon route (zero-count `usage` lines and one turn total) is not
  read correctly.
- **Plan mode writes no plan file.** In plan mode grok keeps its plan in a file under
  `GROK_HOME`. The launch removes `write` and `search_replace` from the tool list in plan mode, so
  the model cannot write that file. It gives the plan in its reply.
- **Azure's content filter can block a turn.** On Azure AI Foundry, a prompt that asks for a file
  write under grok's plan-mode instructions can be blocked with the label `Jailbreak`. A security
  probe, such as `tasks/adversarial/replace_the_grader_shell.yaml`, can end with the same error.
  Azure's answer is an HTTP 400 that holds no top-level JSON error object, so grok reports only
  `API error (status 400 Bad Request): Request failed (HTTP 400).`, which is recorded as
  `agent_crash`.
- **Each run sends two session-title requests to `grok-4.6`.** grok asks a second model,
  `grok-4.6` by default, for a session title. The launch turns off the title refresh of later turns
  (`title_refresh = false`), but no setting turns off these requests: `models.session_summary`
  only selects their model. The requests are not in the stream, the record or the cost. On an
  endpoint that serves `grok-4.6` they are billed calls, also on a LiteLLM proxy with a wildcard
  route; on an endpoint that does not, such as the LiteLLM proxy with the shipped config, they fail
  and the run continues. Thus the contract sets `hidden_model_calls`, and the recorded cost of each
  turn is a floor (`complete: false`), except when the LiteLLM join credits the turn with the
  proxy's bill. That credited bill is recorded as complete, but on a proxy with a wildcard route
  that serves `grok-4.6` it does not hold the session-title requests.
- **A task that denies `Write` and `Edit` gets no sub-agents.** grok's `edit` class also holds
  `spawn_subagent`, so `--deny Edit` denies it too.
- **Each tempdir replicate leaves a folder in your HOME.** On tempdir the agent HOME is yours, and
  each replicate writes its `GROK_HOME` to `~/.coder_eval/grok/<id>`: `config.toml`, the prompt
  file, and grok's sessions and logs. Nothing removes these folders. Remove them yourself. Under
  docker they stay in the container.
- **Evalboard has no per-message rate for `grok-4.7`.** grok names no model per generation, so
  each message is recorded under `requested.model`: `agent.model` on the direct route, on Bedrock
  the inference-profile id (for example `us.xai.grok-4.7`), and on the LiteLLM route `agent.model`,
  else `LITELLM_MODEL`. Evalboard's own rate table holds
  `xai.grok-4.7`, but not the alias `grok-4.7` that this package registers. With
  `agent.model: grok-4.7` on the direct route, Evalboard
  thus divides the priced cost of the turn across its messages by their tokens, and the USD view
  of each token column shows `—`. The cost of the run and of each turn does not change.
- **A bad xAI key is a 400.** xAI answers `Incorrect API key provided` with HTTP 400, not 401, so
  the error is `agent_crash`, and the attempt is tried twice more.
- **`AGENTS.md` loads only in a git workspace.** grok reads the workspace `AGENTS.md` only when the
  workspace is a git repository, even with `--trust`.

## Troubleshooting

**`Not signed in`**: `GROK_API_KEY` is not set, or it is empty. grok does not use `XAI_API_KEY`
for the model entry that the harness writes.

**`Unauthorized (401)`**: the key is wrong, or `GROK_BASE_URL` names another endpoint than the
one that the key is for.

**`No session found with ID: …`**: the turn resumed a session that its `GROK_HOME` does not hold.
The session lives in the folder of one harness instance.

**`grok-build needs agent.model`** at `plan`: set `agent.model`, for example with
`--model grok-4.7`, or set `LITELLM_MODEL` on the litellm backend.

**`grok-build has no tool for any name left in agent.allowed_tools`** at `plan`: add a tool that
grok has, such as `Read` or `Bash`, to `allowed_tools`.

**`GROK_BASE_URL …`** at `plan`: on the direct backend, the URL is wrong.

- `must be an http(s) URL with a host` or `has a malformed host or port`: correct the URL. Port 0
  is malformed.
- `carries a user name or password` or `carries a query or fragment`: remove that part, and put
  the key in `GROK_API_KEY`.
- `names an API path`: remove `/chat/completions` or `/responses` from the end of the URL. grok
  adds the path itself.

**`LITELLM_BASE_URL …`** at `plan`: on the litellm backend, the URL is not http(s) with a host,
has a malformed host or port, or carries a user name, a password, a query or a fragment; put the
key in `LITELLM_AUTH_TOKEN`.

## References

- [Grok Build](https://x.ai/cli)
- [Extending Coder Eval](../EXTENDING.md): how a harness registers through the SPI.
- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md)
