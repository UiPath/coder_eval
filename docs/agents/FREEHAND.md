---
description: >-
  Run Freehand, the freehand coding-agent CLI, as the agent under evaluation in
  Coder Eval: setup, the Anthropic and the OpenAI provider, the direct, Bedrock
  and LiteLLM routes, and how its event stream maps to the records.
---

# Running Freehand in Coder Eval

## Overview

[Freehand](https://pypi.org/project/freehand-ai/) is a Python terminal coding agent, the
`freehand` CLI of the `freehand-ai` package. It has one tool, `bash`. Coder Eval runs it
**non-interactively**, one process per turn, with the prompt on stdin:

```bash
freehand -p - --json --provider=<anthropic|openai-responses> [--model=<model>] \
  [--api-base=<url>] --api-key-env=<variable> [--resume=<session>]
```

Each value from the task or the stream is attached to its flag with `=`, so a value that starts
with `-` is not read as a flag.

`--json` writes **newline-delimited JSON events** on stdout, one event per line. The runner
stores each line in `stream.jsonl`, and the [harness](../GLOSSARY.md#harness) decodes the lines
into the [trajectory](../GLOSSARY.md#trajectory), as for every other agent.

Freehand speaks the Anthropic Messages API (`provider: anthropic`, the default) or the OpenAI
Responses API (`provider: openai`). The harness sends it to one of three routes: the **direct
route** (the Anthropic API, `api.openai.com` or the OpenAI-compatible endpoint in
`FREEHAND_OPENAI_BASE_URL`), the **Bedrock route** (`--backend bedrock`, the Anthropic provider
only) or the **LiteLLM route** (`--backend litellm`, both providers). The tested endpoints are the
Anthropic API and Bedrock with `claude-haiku-5-5`, an Azure OpenAI deployment with
`gpt-6-luna`, and the LiteLLM proxy with `z-ai/glm-5.3-flash`.

## Setup

### 1. Install the freehand CLI

Freehand is a Python package. Install its CLI apart from coder-eval:

```bash
uv tool install freehand-ai==0.1.5     # or: pipx install freehand-ai
freehand --version                      # freehand 0.1.5
```

The harness package `coder_eval_freehand` is the `[freehand]` extra
(`uv tool install 'coder-eval[freehand]'`) and has no third-party Python dependency. It does not
install `freehand-ai`. The contract accepts freehand 0.1.5 and later (see
[Run-Limit Parity](HARNESS_PARITY.md#how-each-harness-reports)).

### 2. Choose a provider and a route

Freehand reads its key only from the variable that `--api-key-env` names, and the launch names
it. Thus you set a key, not a Freehand login.

#### Anthropic API (tested)

The default provider on the direct route:

```bash
ANTHROPIC_API_KEY=<the Anthropic key>
```

Set `agent.model`, for example `claude-haiku-5-5`.

#### OpenAI API and Azure OpenAI

`provider: openai` on the direct route calls `https://api.openai.com/v1`, Freehand's default
endpoint for the Responses API, or the OpenAI-compatible endpoint that `FREEHAND_OPENAI_BASE_URL`
names. The key is in `OPENAI_API_KEY` for both. The provider is tested on an Azure OpenAI
deployment:

```bash
FREEHAND_OPENAI_BASE_URL=https://<resource>.openai.azure.com/openai/v1
OPENAI_API_KEY=<the Azure OpenAI key>
```

Set `agent.model` to the deployment name, for example `gpt-6-luna`. For Freehand's default
endpoint, leave `FREEHAND_OPENAI_BASE_URL` unset and put the OpenAI key in `OPENAI_API_KEY`. A
task cannot set the endpoint: a stored task file must not choose the host that gets your key.
Freehand saves the URL in the session's `config.json`, so a resumed session keeps the endpoint of
its first turn.

Freehand's OpenAI provider does not run on Bedrock. A run whose judges or simulator must run on
Bedrock passes `--backend direct` and sets `EVALUATION_BACKEND=bedrock` with the Bedrock settings
(see [API Routing](../USER_GUIDE.md#api-routing--benchmarking)). The agent then calls the endpoint
in `FREEHAND_OPENAI_BASE_URL`, and the plan records a direct agent route and a Bedrock judge route.

#### AWS Bedrock (tested)

The Bedrock route is `--backend bedrock` (or `API_BACKEND=bedrock`):

```bash
API_BACKEND=bedrock
AWS_BEARER_TOKEN_BEDROCK=<a Bedrock API key>
AWS_REGION=us-east-1
BEDROCK_MODEL=us.anthropic.claude-haiku-5-5
```

Freehand calls `https://bedrock-runtime.<AWS_REGION>.amazonaws.com/anthropic` with the Anthropic
provider, and the launch gives it the token. `plan` refuses `provider: openai` on this route. The
model is `agent.model`, else `BEDROCK_MODEL`. The harness changes a Claude alias into the
inference profile of the region: `claude-haiku-5-5` becomes
`us.anthropic.claude-haiku-5-5` in `us-east-1`. A model id with a region prefix is
not changed.

#### LiteLLM proxy (tested)

The LiteLLM route is `--backend litellm` (or `API_BACKEND=litellm`). Start the proxy with
`tools/litellm_proxy/start-litellm.sh`. The proxy calls the model below through OpenRouter, so it
needs `OPENROUTER_API_KEY` too. Then set:

```bash
API_BACKEND=litellm
LITELLM_BASE_URL=http://localhost:4000
LITELLM_AUTH_TOKEN=<the proxy's master key>
LITELLM_MODEL=z-ai/glm-5.3-flash
```

`LITELLM_BASE_URL` is the proxy root. The Anthropic provider calls it as written, and for the
OpenAI provider the harness adds `/v1`. The launch gives Freehand the key in `LITELLM_AUTH_TOKEN`.
The model is `agent.model`, else `LITELLM_MODEL`, and it must be a model that the proxy serves;
it goes to the proxy as written. `plan` refuses a `LITELLM_BASE_URL` that is not an http(s) URL
with a host, that has a malformed host or port, or that carries a user name, a password, a query
or a fragment.

To serve an Atlas Cloud model instead, put `ATLASCLOUD_API_KEY` in the proxy's environment
(a key from [the Atlas Cloud console](https://console.atlascloud.ai/api-keys))
and set `LITELLM_MODEL=atlascloud/qwen/qwen3.5-flash`. That route returns no per-call cost and the
rate card has no entry for this model, so its cost is recorded as unmeasured and a task with
`run_limits.max_usd` is refused (register a rate with `register_pricing` to price it).

## Usage

### Command line

```bash
coder-eval run tasks/freehand_smoke_test.yaml
coder-eval run tasks/my_task.yaml --type freehand --model claude-haiku-5-5
coder-eval run tasks/freehand_smoke_test.yaml --backend bedrock
```

### Task definition (YAML)

```yaml
agent:
  type: "freehand"
  provider: "openai"         # optional: the default is anthropic
  model: "gpt-6-luna"        # required on the direct route
```

The fields that every harness accepts are in
[`BaseAgentConfig`](../TASK_REFERENCE.md#baseagentconfig). Freehand adds one field of its own,
`provider`: `anthropic` runs `--provider=anthropic`, and `openai` runs
`--provider=openai-responses`.

### Model selection

`agent.model` is required on the direct route: `plan` refuses a `freehand` task without it,
because the default model of Freehand is not a cheap one. On the Bedrock route `BEDROCK_MODEL`,
and on the LiteLLM route `LITELLM_MODEL`, is the model when the task sets none.

### Skills

A `plugins:` entry names a plugin root or a bare skills directory:

```yaml
agent:
  plugins:
    - type: "local"
      path: "$SKILLS_REPO_PATH"
```

`plan` refuses an unset variable, a missing directory, or a path with no `SKILL.md`. The builder
copies the skill directories into the environment. Freehand reads
`$FREEHAND_HOME/skills/*/SKILL.md`, so the launch starts `freehand` through a `/bin/sh` script
that first copies each staged skill folder into that directory, before each turn: a skill root
that holds a `SKILL.md` is one skill, else each of its folders that holds one is. For two skills
with one name, the later root wins. Only skills reach Freehand: a plugin's agents, hooks, commands and MCP servers do
not. A `skill_triggered` criterion credits a `bash` call that reads a `skills/<name>/` path.

## How the launch configures Freehand

- **One `FREEHAND_HOME` per [replicate](../GLOSSARY.md#replicate).** Each harness instance makes
  a folder `.coder_eval/freehand/<id>` under the agent's HOME, and the launch sets
  `FREEHAND_HOME` to it. Freehand keeps its config and its sessions there. On tempdir that HOME
  is yours, so the folder is `~/.coder_eval/freehand/<id>`. Two replicates never share a folder.
- **Each turn uploads `config.json`** into that folder. It sets `cache_keepalive_s: 0`, so
  Freehand sends no hidden `max_tokens: 0` requests to keep the prompt cache warm, and
  `unbounded_connection_retries: false`. It sets `stream_idle_timeout_ms: 120000`, so Freehand
  connects a silent stream again before the runner calls the turn stalled (300 s).
- **The prompt goes on stdin** (`-p -`), and the runner closes stdin after it.
- **The env** sets `FREEHAND_HOME`, and it sets `ANTHROPIC_AUTH_TOKEN` to an empty value, because
  the Anthropic SDK sends that token when it is set. `--api-key-env` names the key variable. For
  the OpenAI provider on the direct route, `--api-base` is the URL in `FREEHAND_OPENAI_BASE_URL`
  when it is set. On the direct route the runner gives Freehand the key of its provider
  (`ANTHROPIC_API_KEY` or `OPENAI_API_KEY`) and blanks the other one. On the Bedrock route the
  launch gives it `AWS_BEARER_TOKEN_BEDROCK` from the settings, and on the LiteLLM route
  `LITELLM_AUTH_TOKEN`. No key is written to a file or put on the command line. Freehand runs each
  `bash` call in a login shell, so on tempdir the env sets `HOME` and `ZDOTDIR` to the build's
  login-shell profile folder, whose profiles restore your HOME and the mock folders.
  `FREEHAND_HOME` stays under your HOME.
- **The workspace is not trusted.** The launch writes no trust key, so Freehand does not load the
  workspace `AGENTS.md`, `CLAUDE.md` or `.agents/skills`.
- **A fresh home holds no `auth.json`**, so a ChatGPT sign-in never replaces the key.

## Permissions

The contract is in [Run-Limit Parity](HARNESS_PARITY.md#what-each-harness-honours). Freehand has
one tool, `bash`, and asks for no approval. It has no tool list and no permission mode, so
`permission_mode`, `allowed_tools`, `disallowed_tools` and `system_prompt` are unsupported: `plan`
warns and drops them, and `plan --strict` refuses them. Freehand takes no system prompt, because a
fresh session writes its `prompt.md` from the file of the package.

The native tool `bash` is the canonical `Bash`. A `command_executed` criterion works, and a
`tool_used` criterion for `Read`, `Edit`, `Write` or another tool never matches.

## Telemetry

| Freehand event | Becomes |
| --- | --- |
| `session` | the session id |
| `model_call` | the start of a generation |
| journal `model_call` record | the usage of the generation of its turn |
| journal `tool_error` record | the error of its tool call, when the result has no suffix |
| `text` | reply text |
| `reasoning` | a thinking block of the generation, not reply text |
| `tool_start` | a tool call that starts |
| `tool_end` | the end of the oldest open tool call, with the status of the suffix of its result |
| `retry` | a provider retry, of the kind that its HTTP status gives |
| `context_edit`, `compaction` | a context compaction |
| `result` | the usage total of the turn, the applied model and the turn end |

**Timing.** Freehand stamps no line, so the runner's own clock bounds each window
(`timing_basis: turn_clock`). A generation closes at the next `model_call`, at `result` or at the
end of the stream. The runner reads the session journal,
`$FREEHAND_HOME/sessions/*/log/journal.jsonl`, about each 0.5 s, so a window can end up to one
read later than its stdout line.

**Tokens** come from the session journal, one count for each model call
(`usage_granularity: generation`). The journal's `model_call` record of turn N measures the
generation that the `model_call` line of turn N opened, with the `compaction` records of that
turn added. Freehand's `input_tokens` holds both cache buckets, so the fresh input is
`input_tokens` less `cached_tokens` and `cache_write_tokens`. A `reasoning_tokens` of 0 is
unmeasured. The `result` line holds the totals of the whole session, so the turn's usage total is
the difference from the previous `result` of the same session, and a resumed turn books only its
own tokens. An attempt that writes no `result` (stopped, timed out, stalled or capped) books what
its generations measured, and the next `result` of the same session books only the rest.

**Cost.** Freehand reports no cost to the harness (`reports_cost: no`), so the rate card prices
the turn. A LiteLLM run carries no cost tag, because Freehand sends no custom header. Thus the
proxy's cost log credits no turn, and the cost stays the rate-card estimate.

**Tool calls.** The output of a call is the text that Freehand returns. The status comes from the
suffix that Freehand appends to that text after the output of a command that ran: `[exit 0, …]` is
`success`, another exit code is `error` (`exit code <n>`), and `[killed after <n>s timeout]` is
`error`. The command cannot write after the suffix, so on a call that ran the suffix is Freehand's
own. A call that did not run takes no status from its text, because that text can end with the
arguments that the model sent or with what a hook wrote. The decoder reads the suffix only when the
tool is `bash` and `command` is a string, and not when the result starts with
`bash: blocked by hook: `. A call that did not run, or a result with no suffix, takes its status
from the journal: a `tool_error` record (the tool raised) makes it `error` with its text, and else
(arguments that are not valid JSON or that Freehand refuses, a call that a hook blocked, or an
unknown tool) it is `unknown`. No journal record makes a call `success`.

**Turn limits.** Each model call opens one generation, so `run_limits.max_turns` and
`expected_turns` apply to Freehand: the runner stops the turn at `max_turns`, and records an overage
of `expected_turns` on the row without a stop.

**Errors and turns.** `result.status` names the outcome, not the exit code:

| `result.status` | Becomes |
| --- | --- |
| `done`, `replied` | a completed turn |
| `stopped_refusal` | a refusal |
| `context_full` | `agent_context_limit` |
| `stopped_usage_limit` | `agent_billing_error` |
| `error`, with no `usage` (the key check before the first request) | `agent_auth_error` |
| `error`, with `usage` | `agent_crash` |
| any other status | a turn that is not completed, with no error |

A stream with no `result` line has no turn end, so the attempt reads as truncated. The `session`
id is the replicate's session, and a later turn passes `--resume=<id>` in the same
`FREEHAND_HOME`, so a dialog continues in the same Freehand session.

## Running in Docker

The framework image carries freehand 0.1.5 in its own venv (`/opt/freehand`), linked to
`/usr/local/bin/freehand`. Docker is the recommended driver: Freehand starts each command in a
session of its own, so a process that a command starts in the background escapes the tempdir
sweep, after the runner kills `freehand` and also after `freehand` exits normally, but not the
sweep of docker.

The launch carries the key of the provider from the host, with no `env_passthrough` entry. On the
Bedrock route it carries `AWS_BEARER_TOKEN_BEDROCK`, and on the LiteLLM route `LITELLM_AUTH_TOKEN`
and the proxy URL that the container reaches. The container gets no Freehand file from the host
HOME.

```bash
make docker-image
coder-eval run tasks/freehand_smoke_test.yaml --driver docker
```

Use the docker driver for untrusted runs: the container is the boundary (see
[Docker Isolation](../DOCKER_ISOLATION.md)).

## Known limitations

- **A call that did not run is `unknown`.** Freehand appends no suffix and writes no end record
  for arguments that are not valid JSON or that it refuses (for example a bad `timeout_s`), for a
  call that a `pre_bash` hook blocks, or for an unknown tool.
- **A limit can stop a turn one model call late.** A generation, or a tool call whose result has
  no suffix, that has no journal record waits for the next record of a later call, so a
  `max_turns` or `max_tool_calls` stop lands one model call late, and the stall watchdog is off
  while such a call waits. The turn deadline still applies. Freehand's own limit of 1000 model
  calls stays.
- **With no journal record, the limits wait for the end of the turn.** When the runner reads no
  journal record (a read that keeps failing, a glob that matches nothing, or a Freehand release
  that writes another journal shape), each fact after the end of the first generation waits until
  the turn ends. `max_turns` and `max_tool_calls` do not fire in the turn, and the stall watchdog
  sees the first generation open with no call running, so a later command that writes no line for
  300 s (a `timeout_s` above 300) stops the turn as a stall. The turn deadline still applies. The
  sign is a `stream.jsonl` with no `src: "follow"` line.
- **The agent can write to its journal.** The journal is under the agent's HOME. A forged record can
  change the usage of a generation, so a token or USD budget can stop the turn early or late, and it
  can make a call that did not run `error` or `unknown`. It cannot make a call `success`.
  [Known residual risks](https://github.com/UiPath/coder_eval/blob/main/SECURITY.md#known-residual-risks)
  has the full list.
- **After a kill, the next turn can book less.** Freehand saves its session totals after the tool
  calls of a model call. After a kill in those tool calls, the next turn of the session can book
  up to one model call less, or an unmeasured bucket.
- **The workspace instructions do not load.** The workspace `AGENTS.md`, `CLAUDE.md` and
  `.agents/skills` do not reach the agent.
- **A wrong key is a crash.** The HTTP 401 of a wrong key has no structured status in `--json`, so
  it is `agent_crash`, and the attempt is tried twice more. A missing key is `agent_auth_error`,
  which is not retried.
- **The other provider's key alone stops the turn.** With `provider: openai` and only
  `ANTHROPIC_API_KEY` on the host (or the reverse), the launch carries the key that the host
  holds, and Freehand's key check stops the turn with `agent_auth_error`.
- **Windows is not supported.** Freehand refuses native Windows, so a tempdir run on a Windows
  host stops at the CLI version probe, and `plan` refuses docker on a host that is not POSIX.
- **The runtime kit has no Freehand.** A task on its own base image needs `freehand` in that
  image, else the run stops at the CLI version probe.
- **Few OpenAI models are tested.** The OpenAI provider is tested with `gpt-6-luna` on an Azure
  OpenAI deployment and with `z-ai/glm-5.3-flash` through the LiteLLM proxy.
- **Each tempdir replicate leaves a folder in your HOME.** On tempdir each replicate writes its
  `FREEHAND_HOME` to `~/.coder_eval/freehand/<id>`: `config.json` and Freehand's sessions. Nothing
  removes these folders. Remove them yourself. Under docker they stay in the container.

## Troubleshooting

**`freehand needs agent.model on the direct backend`** at `plan`: set `agent.model`, for example
with `--model claude-haiku-5-5`.

**`freehand runs the openai provider on the direct or the litellm backend, not bedrock`** at
`plan`: remove `provider: openai`, or use another backend.

**`LITELLM_BASE_URL …`** or **`FREEHAND_OPENAI_BASE_URL …`** at `plan`: the URL is not http(s)
with a host, has a malformed host or port, or carries a user name, a password, a query or a
fragment; put the key in `LITELLM_AUTH_TOKEN` or in `OPENAI_API_KEY`. A `FREEHAND_OPENAI_BASE_URL`
whose path ends in `/responses` is also refused, because Freehand adds that path itself.

**`did not report its version`**: there is no `freehand` on the PATH of the environment, or the
host is Windows.

**`No Anthropic API key`** or **`Not signed in`** (`agent_auth_error`): the key of the provider is
not set. Set `ANTHROPIC_API_KEY` for `provider: anthropic`, and `OPENAI_API_KEY` for
`provider: openai`.

**`did not accept the API key (HTTP 401)`** (`agent_crash`): the key is wrong. A wrong Azure
OpenAI key gives the same error.

**`does not know the model … or the address (HTTP 404)`** (`agent_crash`): on Azure OpenAI,
`agent.model` is not the name of a deployment of the resource, or `FREEHAND_OPENAI_BASE_URL` does
not end in `/openai/v1`.

**`CERTIFICATE_VERIFY_FAILED`** with `provider: openai`: the OpenAI provider verifies TLS with the
CA paths of the Python that runs Freehand. A python.org Python on macOS with no certificate
install has none. Install Freehand with `uv tool install`, or set `SSL_CERT_FILE` to a CA bundle.
The Anthropic provider is not affected.

## References

- [freehand-ai on PyPI](https://pypi.org/project/freehand-ai/)
- [Extending Coder Eval](../EXTENDING.md): how a harness registers through the SPI.
- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md)
