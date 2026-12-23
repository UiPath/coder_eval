---
description: >-
  Run Delegate, UiPath's coding agent over the public @uipath/delegate-sdk, as
  the agent under evaluation in Coder Eval: the SDK install, the credential,
  the model ids, the config fields, and how its events map to the records.
---

<a id="running-the-delegate-agent-in-coder-eval"></a>

# Running Delegate in Coder Eval

## Overview

Delegate is UiPath's coding agent. Its model runs in the UiPath backend. Its tools (shell, files,
Office and PDF) run on your machine, through the interop process that the SDK starts. So the
file-based criteria work as they do for every other agent.

Coder Eval drives the public npm package `@uipath/delegate-sdk` through a small Node host, one
process per turn:

```bash
node <agent HOME>/.coder_eval/delegate/host.mjs <sdk>/dist/index.mjs < credentials-then-request
```

The [harness](../GLOSSARY.md#harness) uploads `host.mjs` under the agent HOME. Stdin holds two lines. The first is the
credential, `{"type":"credentials","values":{...}}`, which the runner never stores. The second is
the request: the prompt, the session id and the SDK options. The request holds no credential. The
host writes **newline-delimited JSON** on stdout, one line per SDK event, plus
its own `coder_eval/init`, `coder_eval/usage`, `coder_eval/result`, `coder_eval/error` and
`coder_eval/interrupted` lines. The runner stores each line in `stream.jsonl`, and the harness
decodes the lines into the [trajectory](../GLOSSARY.md#trajectory), as for every other agent.

The kind is part of the `[uipath]` extra. Without the extra, a `delegate` task fails at load with
`unknown agent type 'delegate'`.

## Setup

<a id="1-install-node-and-the-delegate-sdk"></a>

### 1. Install the extra, Node and the SDK

Install Coder Eval with the `[uipath]` extra, and put Node.js on your `PATH`. Then install the
SDK. It is a public package on npmjs, and it needs no token:

```bash
mkdir -p ~/delegate-sdk && cd ~/delegate-sdk
npm init -y
npm install @uipath/delegate-sdk@1.202.0
```

The contract accepts SDK 1.202.0 up to, not including, 1.203.0 (see
[Run-Limit Parity](HARNESS_PARITY.md#how-each-harness-reports)). From 1.203.0 the SDK's
`sendMessage` takes another argument shape, so a later release is refused at the start of each
replicate: install the release that `make delegate-sdk` names.

> If your global npm configuration points the `@uipath` scope at another registry (for example
> GitHub Packages), the install fails. Add a local `.npmrc` in the install directory before you
> install. It holds no token; it only sends the scope back to npmjs:
>
> ```bash
> printf '@uipath:registry=https://registry.npmjs.org/\n' > .npmrc
> ```
>
> `make delegate-sdk` does the same with no `.npmrc`: it passes the registry on the command line.
> Never put an `.npmrc` that holds a token inside `node_modules`: under docker the agent can read
> that directory (see [Running in Docker](#running-in-docker)).

Tell Coder Eval where the SDK is. Set **one** of these names:

| Variable | Purpose |
| --- | --- |
| `DELEGATE_SDK_NODE_MODULES` | The install root, the directory that holds `node_modules/@uipath/delegate-sdk`. |
| `DELEGATE_SDK_PATH` | The full path of the SDK's `dist/index.mjs`. It wins over `DELEGATE_SDK_NODE_MODULES`. |

When a name is set and the file is not there, Coder Eval does not look anywhere else. When you
set neither name, it looks for `node_modules/@uipath/delegate-sdk/dist/index.mjs` in the current
directory, then in each parent directory, then in your home directory. When it finds no SDK, the
harness reports no version, so the row ends as `BUILD_FAILED` before the workspace is built.
The message says that the harness "did not report its version": check
`DELEGATE_SDK_PATH` or `DELEGATE_SDK_NODE_MODULES` first. When the SDK disappears after that check, the turn ends with a `config` error that
names both variables. A `config` error is never retried.

<a id="3-authenticate"></a>

### 2. The credential

Coder Eval reads the credential from the five `DELEGATE_` names, and the token also from
`DELEGATE_AUTH_TOKEN_FILE`. The bare names (`AUTH_TOKEN`, `TENANT_ID`, `ORG_ID`, `ORG_SLUG`,
`TENANT_SLUG`) are not read: other tools (npm, Vault, Terraform) also export them. The session
reads the values once (after `.env`); only the token file is read again, at each turn's launch. The
runner writes the values to the host as the **first stdin line**, which it never stores. The host
builds the SDK's `auth` object from that line only, never from its environment. Before it loads
the SDK, it also deletes the five names, with and without the prefix, from its own environment, so
no tool that the SDK starts inherits them.

| Variable | Purpose |
| --- | --- |
| `DELEGATE_AUTH_TOKEN` | The access token. Required. |
| `DELEGATE_TENANT_ID` | The tenant id, a GUID. Required. |
| `DELEGATE_ORG_ID` | The organization id, a GUID. Required. |
| `DELEGATE_ORG_SLUG` | The organization name. `DELEGATE_ENV` needs it. |
| `DELEGATE_TENANT_SLUG` | The tenant name. `DELEGATE_ENV` needs it. |
| `DELEGATE_AUTH_TOKEN_FILE` | A file that holds the token, read at each turn's launch; a readable file wins over `DELEGATE_AUTH_TOKEN`. An `os.pathsep` list: the first readable entry wins. A `UIPATH_ACCESS_TOKEN=` line (the `uip login` file `~/.uipath/.auth`) is the token, else a file of one line with no `=`. A file with no token, such as a half-written one, falls back to `DELEGATE_AUTH_TOKEN`. A path, not a credential. |
| `DELEGATE_INTEROP_URL` | An interop that the SDK connects to instead of starting its own, on the local driver only (see [Sessions and dialogs](#sessions-and-dialogs)). Not a credential. |

The host checks the token, the tenant id and the org id before it calls the SDK's `initialize()`.
When one of them is missing, the turn ends with a `config` error that names each missing name.

The coder-eval `--backend` flag (or `API_BACKEND`) does not route Delegate's model calls, and the
plan records no agent route. The judge and simulator routes are still resolved as for any task (see
[API Routing](../USER_GUIDE.md#api-routing--benchmarking)). It is not the Delegate backend below.

<a id="2-choose-a-backend"></a>

Select the backend with one of these names:

| Variable | Purpose |
| --- | --- |
| `DELEGATE_ENV` | The cloud environment (`alpha`, `staging`, `production` or `localhost`). The SDK makes the backend URL from it and the two slugs. |
| `DELEGATE_BACKEND_URL` | The full URL of the agent service. |

The harness sends them in the request, as the SDK options `environment` and `backendUrl`; the
host does not read them from its environment. The host checks the backend before `initialize()`
too. When neither name is set, or when the SDK cannot make a URL from `DELEGATE_ENV` and the
slugs, the turn ends with a `config` error. The host deletes `BACKEND_URL` from its own
environment, so a stray value cannot select the backend.

The host sets `DELEGATE_TELEMETRY_DISABLED=1` when you did not set it, so the SDK sends no
telemetry of its own.

Coder Eval reads `.env`, so you can put these names there:

```bash
DELEGATE_AUTH_TOKEN="<token>"
DELEGATE_TENANT_ID="<tenant GUID>"
DELEGATE_ORG_ID="<organization GUID>"
DELEGATE_ORG_SLUG="<organization name>"
DELEGATE_TENANT_SLUG="<tenant name>"
DELEGATE_ENV="alpha"
DELEGATE_SDK_NODE_MODULES="/path/to/delegate-sdk"
```

### 3. Get the values from `uip login`

The UiPath CLI is one source of these values. `uip login` writes `~/.uipath/.auth`. Map its
values to the `DELEGATE_` names:

| Variable | The `uip login` value |
| --- | --- |
| `DELEGATE_AUTH_TOKEN` | `UIPATH_ACCESS_TOKEN` |
| `DELEGATE_ORG_ID` | `UIPATH_ORGANIZATION_ID` |
| `DELEGATE_TENANT_ID` | `UIPATH_TENANT_ID` |
| `DELEGATE_ORG_SLUG` | `UIPATH_ORGANIZATION_NAME` |
| `DELEGATE_TENANT_SLUG` | `UIPATH_TENANT_NAME` |

**The token lasts 1 hour.** Before a session or a suite, run `uip login status` (it refreshes the
saved login), then map the values again. When the token is a JWT whose `exp` has passed, the host
refuses it before `initialize()` with an `auth` error. It reads `exp` only to fail early; the
backend still checks every token. A `401` from the backend is an `agent_auth_error` too. Both mean that
the token expired or is wrong, not that the code is wrong. Never commit the token.

Coder Eval does not read the SDK's own saved login. The SDK needs the `auth` object and does not
read that file itself. A refresh token that each [replicate](../GLOSSARY.md#replicate) copies would also race when replicates
run in parallel.

## Usage

### Command line

```bash
coder-eval run tasks/delegate_smoke_test.yaml
coder-eval run tasks/agents/delegate_fizzbuzz.yaml
coder-eval run tasks/my_task.yaml -D agent.type=delegate -D agent.model=gpt_6_luna
```

### Task definition (YAML)

```yaml
agent:
  type: "delegate"
  model: "gpt_6_luna"          # a Delegate id, with underscores
  effort: "medium"               # optional: low, medium, high, xhigh or max
  project_id: "invoice-approval" # optional: the SDK's wiki key
  enable_computer_use: false     # the default
```

### Model selection

`agent.model` goes to the SDK as written. The backend spells its model ids with **underscores**,
for example `gpt_6_luna`. A hyphen id (`gpt-6-luna`) fails. When you set no model, the SDK
selects one, and the `coder_eval/init` line records it.

The harness reports no cost (`reports_cost: no`), so Coder Eval prices the tokens from the rate
card. These ids have a rate:

- Every model that the core table prices, except a key with a provider prefix (`provider/model`),
  has an id: the core key with `-` and `.` changed to `_`, for example `claude_opus_5_5` or
  `gpt_6_1_sol`. Each one uses the core rate, so a new core row gives a new id.
- `kimi_k3`, which uses the core rate of `moonshotai/kimi-k3`.
- The ids with a rate of their own: `virtuoso_1_5`, `virtuoso_2_0`, `kimi_k2_7_code` and
  `glm_5_3_flash`.

To see the full set, run:

```bash
uv run python -c "from coder_eval_uipath.delegate.pricing import rates; print(sorted(rates()))"
```

A `run_limits.max_usd` task needs one of these ids. `gpt_6_luna` is the cheapest id that the
live suite uses.

### Config fields and their SDK options

The fields that every harness accepts are in
[`BaseAgentConfig`](../TASK_REFERENCE.md#baseagentconfig). Delegate adds three fields of its own:

- **`effort`**: the reasoning effort, sent as the SDK's `effort`. It accepts `low`, `medium`,
  `high`, `xhigh` or `max`. Any other value fails at load. The default is `None`, which sends no
  effort.
- **`project_id`**: the SDK's `projectId`, a client-side key for the SDK's wiki (its stored
  notes). The SDK never sends it to the backend. With `None`, the wiki state belongs to the
  session.
- **`enable_computer_use`**: the SDK's `enableComputerUse`. The default is `false`, and the SDK's
  own default is `true`. `false` removes the screen tools only (screenshots, the window list, UI
  automation). The file, shell, Office and PDF tools stay. `true` needs the macOS Accessibility
  and Screen Recording grants, and the SDK fails on Linux when it is `true`.

Each field becomes an SDK option:

| Field | SDK option |
| --- | --- |
| `model` | `model` |
| `effort` | `effort` |
| `project_id` | `projectId` |
| `enable_computer_use` | `enableComputerUse` |
| `plugins` | `bundledSkillsPath` (`<staged plugin root>/skills`; on tempdir with two or more skill roots or one root that is a skill, one folder that the host fills) |

The harness also sends `workingDirectory` (the workspace), and `shellPathPrepend` when the
workspace adds directories to `PATH`. It always sends **`enableConnections: false`**, so an eval
never reaches the tenant's connections (Jira, Slack, Teams). It always sends
**`toolSettings: {agentTypes: []}`**, so the SDK offers no sub-agent tools (`Agent`,
`SendMessageToAgent`, `InterruptAgent`): a sub-agent's model calls would be missing from the usage
lines. It never sends `maxSteps`: the SDK does not enforce it, and the runner's own caps stop a
turn.

### Refused fields

The SDK has no system prompt, no permission mode and no tool filter. So `coder-eval plan --strict`
refuses a Delegate task that sets `system_prompt`, `permission_mode`, `allowed_tools` or
`disallowed_tools`. Without `--strict`, `plan` drops such a field with a warning for now. The `session_id` field of coder-eval 0.12 does not exist: every replicate would
continue one backend conversation, and the replicates would not be independent. A task that sets
it fails at load.

## Permissions

Delegate has no permission prompt, and Coder Eval cannot restrict its tools. The agent runs every
tool it has, with your permissions. Run Delegate only on tasks that you trust. A task that sets no
`permission_mode` records `null`: Delegate has no mode.

<a id="skills-discovery"></a>

## Skills

Coder Eval stages the `plugins:` entries and sends the staged `skills` directory as the SDK's
`bundledSkillsPath`. The SDK loads each skill folder in that directory. On tempdir each source
gives its own skill root; with two or more, or with one root that is itself a skill (it holds
`SKILL.md`), the host copies the skill folders into one folder under the agent HOME
(`.coder_eval/delegate/skills/<id>`, one for each replicate) before the SDK starts, and sends that
folder. For two skills with one folder name, the later root wins. Only skills reach Delegate: a
plugin's agents, hooks, commands and MCP servers do not.

**Only the staged skills load.** Before it imports the SDK, the host hides the two macOS skill
directories of the UiPath Delegate and UiPath Assistant desktop apps from the SDK, and deletes
`DELEGATE_BUNDLED_SKILLS_PATH` and `DELEGATE_UIPATH_SKILLS_PATH` from its environment. The
`coder_eval/init` line names the skill paths that the SDK applied (`skillPaths`). The host does
not run on Windows, so it does not hide the Windows directories.

The SDK can also download the tenant's remote copies of enabled skills into the agent HOME. On
the test tenant it added none. A tenant with remote skills could add them next to the staged
ones, and `skillPaths` would not show it.

## Sessions and dialogs

Each turn is a new host process. The `coder_eval/result` line carries the SDK's session id. The
next turn of the replicate sends it back, and the SDK resumes the session in the new process. A
dialog task therefore keeps its history across turns. Each replicate starts a new session.

Under docker the agent HOME of each replicate holds the SDK's HOME state. So a replicate never
attaches to the interop process of another replicate. On tempdir the agent HOME is your own, so
parallel replicates share the SDK's `~/.delegate-sdk/interop.pid` and can stop each other's interop.
On tempdir, set `DELEGATE_INTEROP_URL` to one interop you start
(`<runtime>/interop/UiPath.Aria.ComputerUse.Api --urls=http://localhost:5055`) when `-j` is
above 1. Under docker the URL is never sent.

## Telemetry

| Host line | Becomes |
| --- | --- |
| `coder_eval/init` | the model that the SDK selected, and the skill paths it applied |
| `thinking` | reasoning text |
| `message` | reply text |
| `coder_eval/usage` | the end of one generation, with its tokens |
| `tool_call` | a tool call starts |
| `tool_result` | the tool call ends |
| `error`, `coder_eval/error` | a harness error |
| `session_start`, `coder_eval/result` | the session id (the next turn resumes it) |

**Tokens** come from `coder_eval/usage`, one line per model call. The host writes the line
before the next event. The uncached input is `promptTokens` minus `promptTokensCached` minus
`cacheCreationTokens`. It is unmeasured when the cache counts are larger than `promptTokens`.
The reducer then refuses the generation, so the turn crashes. The SDK reports no reasoning count.

**Tool names.** The decoder maps each native name to one name:

| Native name | Name |
| --- | --- |
| `ReadFile` | `Read` |
| `WriteFile` | `Write` |
| `EditFile` | `Edit` |
| `ExecuteBashCommand`, `ExecutePowershellCommand`, `BackgroundCommand` | `Bash` |
| `Glob` | `Glob` |
| `Grep` | `Grep` |
| `ListFiles` | `LS` |
| `WebSearch` | `WebSearch` |
| `WebReader` | `WebFetch` |
| `Todo` | `TodoWrite` |
| `Agent` | `Agent` |
| `LoadSkill` | `Skill` |

All of these names are in the canonical vocabulary, except `LS`. Pi, OpenCode, Grok Build and
Antigravity also report `LS`. A name that the map does not know (for example a desktop skill's
`ExecuteSkillApi`) passes through unchanged. `LoadSkill` is the SDK's skill loader. It reads the
skill inside the call, so no `SKILL.md` read appears in the stream. Its `name` argument becomes
`skill`, the argument that `skill_triggered` reads. All other arguments pass through with no
rename, so the `name` of `ExecuteSkillApi` (an API, not a skill) stays `name`.

**Tool status.** The decoder applies these rules in this order:

1. The step is `interrupted`, or `responseType` is `interrupted`: `unknown`.
2. `responseType` is `rejected`: `permission_denied`.
3. The step is `failed`, or `responseType` is `error`: `error`.
4. All other results: `success`.

**Errors.** The kind comes from structured fields only, never from a message text:

| The line | Kind | Retried |
| --- | --- | --- |
| `coder_eval/error` of kind `config` (no credential or backend, a first stdin line that is not the credentials, or an SDK that disappeared after the version probe) | `agent_config_error` | no |
| `coder_eval/error` of kind `auth` (an expired JWT) | `agent_auth_error` | no |
| a `status` (host line) or `statusCode` (SDK `error` event) of 401 or 403 | `agent_auth_error` | no |
| a status of 402, or the `errorCode` `monthly_spending_limit_exceeded` | `agent_billing_error` | no |
| a status of 429 | `agent_rate_limit` | yes, 5 times, from 60 s |
| any other error | `agent_crash` | yes, twice, from 5 s |

The runner retries an attempt only when it started no tool call. A tool call can change the
workspace, and a retry would run that change again.

The host adds `statusCode` and `errorCode` to an SDK `error` event, from the session's last
actionable error. An `agent_crash` gives way to a later error of another kind; the first other kind
wins. Before the result line, an unhandled rejection is a crash only when the SDK does not handle
it within 2 s: the SDK awaits some promises after they reject. A tool result marked `interrupted` for a call that never
started gives no fact, so it does not block the retry. The result text after an SDK `error`
event is not the agent's reply. A stdout line that is not JSON carries no fact: the SDK prints
its interop address on stdout.

**Generations.** A model call's usage line comes before its tool calls. A call that the model
asks for after the previous call's result joins the same generation. The wait between that
result and the model's next line is timed in that generation's window. When that next line is
the next usage line, the generation ends only after the next model call, so a token or cost
budget sees it one model call later.

**The processes.** The host remembers the process groups of its descendants while the turn runs.
After the result, on SIGINT and on a crash, it kills each remembered group and each descendant
before it exits. So a tool that the agent started in its own group does not outlive the turn.

It then **sweeps the workspace**. It kills each process of its own user that started after the
host and whose working directory is the workspace or below it. This catches a command that a
tool put in the background (`sleep 300 &`): its shell exits at once, and no remembered group
holds it. A process that started before the host is left alone. Two limits:

- A background process that left the workspace before it forked (`cd /tmp && sleep 300 &`) is
  not found, unless a remembered group still holds it.
- In `DIRECT_WRITE` preservation the workspace is your own directory. A process that you start
  in it while the turn runs (a shell, an editor's language server) is killed too.

The host writes its last line and exits only after stdout drains. A failure after the result
line goes to stderr, and the turn stays completed.

## Running in Docker

Delegate runs under `--driver docker` from your host's SDK install. The harness mounts the
install's `node_modules` directory read-only at `/opt/coder-eval/vendor/node_modules`. It mounts
that directory only, never its parent, which can be your HOME; a `node_modules` that is your HOME
or holds it is refused. The agent can read the mount, so it must hold no `.npmrc` with a token,
and no other secret. `DELEGATE_AUTH_TOKEN_FILE` is a host path: the launch reads it on the host.
Four things must hold:

- **A linux-x64 install.** The SDK ships no linux-arm64 runtime. On Linux x64, `make delegate-sdk`
  gives one. On macOS, install a second copy for docker:

  ```bash
  make delegate-sdk DELEGATE_SDK_DIR=tmp/delegate-sdk-linux DELEGATE_SDK_NPM_FLAGS="--os=linux --cpu=x64 --libc=glibc"
  export DELEGATE_SDK_NODE_MODULES=$PWD/tmp/delegate-sdk-linux
  ```

- **A `linux/amd64` container.** On Apple silicon, build the framework image for amd64 with
  `make docker-image DOCKER_PLATFORM=linux/amd64`, and turn on Rosetta in Docker Desktop or
  Rancher Desktop: the SDK's .NET interop crashes under qemu.
- **ICU.** The framework image carries `libicu72` for the interop. A task image on another base
  must install its own ICU package.
- **An install inside a `node_modules` tree, readable by any user.** A `DELEGATE_SDK_PATH` outside
  a `node_modules` tree is not mounted, so the version probe fails and the row ends
  `BUILD_FAILED` ("did not report its version"). npm writes the files world-readable; an install
  made with `umask 077` is not readable by the agent's uid, and the probe fails too.

A platform mismatch (a darwin install, or an arm64 image) passes the version probe and ends each
turn `agent_crash` with the SDK's own message.

**What the boundary holds.** Under docker the token is in no start environment, argv,
`docker inspect` output or stored line in the container: it reaches the host only on its stdin
pipe. It stays in the host's memory. A tool, which is a descendant of the host, cannot read that
memory while the kernel's Yama `ptrace_scope` is 1 or more (the usual setting); at 0 a process of
the agent's uid can.

**On the local driver there is no boundary.** The agent runs with your permissions. The host
deletes the five credential names, with and without the `DELEGATE_` prefix, from its own
environment, so a tool process inherits none of them. It does inherit every other secret you
export. A process of your user can still read the host's start environment
(`/proc/<pid>/environ` on Linux, `ps eww` on macOS), which holds the token when your shell or
`.env` sets it.

<a id="architecture"></a>
<a id="class-hierarchy"></a>
<a id="key-methods"></a>
<a id="turnrecord-format"></a>
<a id="implementation-details"></a>

## How the harness works

**A turn.** For each attempt, the runner starts one Node host process. The host reads the
credentials line and the request on stdin, builds the SDK's `auth` object from the credentials
line, and calls the SDK's
`initialize()`. Then it sends the prompt, and resumes the session when the request holds a
session id. The host writes one JSON line per event. The runner stores each line in
`stream.jsonl` before the harness decodes it. When the turn ends, the host kills the processes of
the turn and exits.

**The records.** Each try at a turn is one [`TurnEntry`](../RECORD_FORMAT.md#turnentry) in
`trajectory.json`: its outcome, its usage, its cost, its model and its final reply. The steps and the tool
calls come from the stored lines, so a replay of `stream.jsonl` gives the same records.

### Timeout handling

When `run_limits.turn_timeout` runs out, the runner sends SIGINT to the host. The host writes its
pending usage lines and a `coder_eval/interrupted` line, kills the processes of the turn, and
exits with code 130. The runner kills a process that ignores the interrupt. The turn ends with
status `timeout` (see
[What a timeout looks like](HARNESS_PARITY.md#what-a-timeout-looks-like)). When the stream is
quiet for 120 s while a generation is open and no tool runs, the runner ends the turn as
`crashed`.

### Error recovery

An error line records a harness error. Its kind comes from structured fields only, and the
kind sets the retry (see the **Errors** table in [Telemetry](#telemetry)). An `agent_config_error`, `agent_auth_error` or
`agent_billing_error` is never retried. The runner retries an attempt only when the attempt started no
tool call. Each attempt is a new host process.

### Non-JSON stdout tolerance

The SDK prints several diagnostic lines on stdout that are not JSON, for example its model and
its interop address. The decoder reads a line that is not JSON as a line with no facts. It does not end the turn.

<a id="differences-from-claude-code-agent"></a>

### Differences from Claude Code

- **Where the model runs.** Delegate's model runs in the UiPath backend. Its tools run on your
  machine.
- **System prompt, permissions and tools.** The SDK has none of them, so `plan --strict` refuses
  `system_prompt`, `permission_mode`, `allowed_tools` and `disallowed_tools`.
- **Processes.** Each turn is a new host process. The next turn resumes the session by its id.
- **Cost.** Delegate reports no cost, so the rate card prices each turn. It reports no reasoning
  tokens.
- **Drivers.** Delegate runs on the local driver and under docker; docker needs a linux-x64
  install and an amd64 container (see [Running in Docker](#running-in-docker)).

The limits that each harness honours are in [Run-Limit Parity](HARNESS_PARITY.md).

## Known limitations

- **No sub-agents.** The harness turns the SDK's sub-agent tools off (see the options above).
- **No reasoning tokens.** The usage line has no reasoning count.
- **The token lasts 1 hour.** A suite that runs longer than the token fails with a `401`, unless
  `DELEGATE_AUTH_TOKEN_FILE` names a file that a refresh (`uip login refresh`) rewrites: each turn's
  launch reads it again.
- **The stop lands between events.** Delegate declares `cooperative_stop`, so `stop_early` and the
  tool-call cap work. The runner sends SIGINT to the host, and the host stops the turn. A call
  that the model emitted before the SIGINT can still finish, so the cap overshoots by at most one
  generation. The live suite measured an overshoot of 0.
- **Docker needs amd64.** The SDK has no linux-arm64 runtime. See
  [Running in Docker](#running-in-docker).

<a id="testing"></a>

## Live tests

The unit tests of the harness are in `vendors/uipath/tests/test_delegate_*.py`, and `make test`
runs them. They need no credential.

The live suite runs its scenarios on the local driver and on both docker drivers: a smoke turn,
a staged skill (and no other skill path), the deadline, the tool-call cap, a resume into a new
process, a background job that must die with the turn, a tool shell that must not see the token,
a bad token that must be an `agent_auth_error`, and (on the local driver) a token file that wins
over a bad token. Under docker, one more case has a tool dump every `/proc/<pid>/environ` and
`cmdline` it can read and checks that the token is in none. It skips when the credential is not
set. The docker drivers skip, with the fix, when the framework image is not amd64.

The live suite reads the five values from `~/.uipath/.auth` (the table in step 3) when the
environment sets none of them. The file wins over `.env`, and the shell wins over both. So run
`uip login` first, and you do not need to copy the token:

```bash
uv run pytest tests/live/harness/test_delegate_live.py -m live -v -n 0 -k local
DELEGATE_SDK_NODE_MODULES=$PWD/tmp/delegate-sdk-linux \
  uv run pytest tests/live/harness/test_delegate_live.py -m live -v -n 0 -k docker
```

The docker half needs the linux-x64 install and the amd64 image above. Afterwards, run
`make docker-image` again, so the native image is back for `make test-docker`.

## References

- SDK package: [`@uipath/delegate-sdk`](https://www.npmjs.com/package/@uipath/delegate-sdk)
- [Run-Limit Parity](HARNESS_PARITY.md)
- [Task Definition Guide](../TASK_DEFINITION_GUIDE.md)
