# 0025. The Freehand harness

## Context

`harnesses/coder_eval_freehand` holds the `freehand` kind, which runs the `freehand` CLI of the
`freehand-ai` PyPI package as a `cli` harness behind the `[freehand]` extra. Freehand speaks the
Anthropic Messages API or the OpenAI Responses API, reads its key from the variable that
`--api-key-env` names, keeps its sessions and its `config.json` under `FREEHAND_HOME`, and has one
tool, `bash`. Its `--json` mode writes one event per stdout line. The `result` line at the end of a
turn holds the totals of the whole session, and no other line holds a token count.

## Decision

- <a id="freehand-print-json-transport"></a>**Freehand is `cli`: `freehand -p - --json`, with the
  prompt on stdin.** `-p -` reads the task from stdin until the end of the file, and the runner
  closes stdin after `CliLaunch.stdin`. `CliLaunch.credentials` is `None`, because Freehand reads
  its key from the exec env. Each value from the task or the stream goes on argv as one
  `--name=value` element.
- <a id="freehand-home-per-replicate"></a>**Each launch uploads `config.json` into the instance's
  own `FREEHAND_HOME`, `.coder_eval/freehand/<id>`** (ADR 0018#each-instance-own-home). It switches
  the prompt-cache keepalive off, because the keepalive sends its own requests and `result.usage`
  holds their tokens (measured: input 83049 with the keepalive, 23877 without it). Its stream
  timeout is below the runner's stall limit, so Freehand connects a silent stream again before the
  runner stops the turn. The kind's `stall_seconds` is 300, not the 120 of the other built-in kinds,
  because during its own retry wait Freehand writes one `retry` line and then nothing. A new home
  holds no `auth.json`, so a ChatGPT sign-in never replaces the key.
- <a id="freehand-key-by-provider"></a>**The class declares `ANTHROPIC_API_KEY` and then
  `OPENAI_API_KEY`, and `contract_for` puts the key of the configured provider first.** So on the
  direct route the agent gets the key of its provider, and the runner blanks the other key (ADR
  0009#agent-gets-one-credential). When the host holds only the other key, the launch carries that
  key, and the credential check of Freehand stops the turn (`AGENT_AUTH_ERROR`). The Bedrock and the
  LiteLLM routes take their key from the settings, and `plan` refuses `provider: openai` on Bedrock.
  No key goes on argv or into `config.json`. `OPENAI_API_KEY` is a model credential of coder-eval,
  so under docker no other kind and no task gets it as a task secret.
- <a id="freehand-openai-endpoint-setting"></a>**The OpenAI provider calls the endpoint that
  `FREEHAND_OPENAI_BASE_URL` names on the direct route, else Freehand's default
  `https://api.openai.com/v1`.** It is a host setting (ADR 0009#key-endpoint-host-setting), which
  the Anthropic provider, the Bedrock route and the LiteLLM route do not read. `plan` also refuses
  it when its path ends in `/responses`, because Freehand adds that path. The message never repeats
  the URL.
- <a id="freehand-cost-tag-cannot-travel"></a>**A LiteLLM run of Freehand carries no cost tag.**
  Freehand sends no custom header, so the proxy records have no run id, the join credits no turn,
  and the cost stays the rate-card estimate (`pipeline/execute_records.py::joined_cost`).
- <a id="freehand-usage-from-journal"></a>**The usage of each generation comes from the journal's
  `model_call` record of its turn, and `result.usage` gives the turn's `UsageTotal`.** The launch
  follows the session journal (ADR 0026), because no stdout line has the tokens of one call.
  `result.usage` holds the totals of the whole session, so the `UsageTotal` is the difference from
  the session's previous `result`; a resumed session that the decoder did not see start has no
  baseline, so each bucket is `None`. The agent can append to its own journal, so the decoder
  ignores a record whose turn is more than one past the last stdout `model_call` of its session;
  `SECURITY.md` (Known residual risks) lists what a forged record can do.
- <a id="freehand-status-gives-error-kind"></a>**`result.status` names the error kind, never the
  exit code.** `context_full` and `stopped_refusal` exit 0. A `result` with status `error` and no
  `usage` object is the credential check that Freehand does before its first request, so it is
  `AGENT_AUTH_ERROR`. Each other `error` is `AGENT_CRASH`, because the HTTP 401 of a wrong key has
  no structured status in `--json`. `stopped_refusal` is a `Refusal`, and `decode.py::STATUS_ERRORS`
  holds the other error kinds.
- <a id="freehand-tool-status-from-suffix"></a>**The status of a `bash` call comes from the suffix
  that Freehand appends to the `tool_end` result, and the journal gives only the error of a call
  whose result has none.** After the output of each command that ran, Freehand appends `[exit N,
  Xs]` or `[killed after Ns timeout]`. The command cannot write after it. A call that did not run
  takes no status from its text, which can end with what the model sent or a hook wrote. The agent
  can append to its journal, so no record makes a call `success`. For a call that did not run, or
  whose result has no suffix, a `tool_error` record gives `error`; else the call is `unknown`.
- <a id="freehand-model-from-result"></a>**`result.model` is the applied model.** It is the model
  id that Freehand was configured with and sent, not a value that the provider returned.
- <a id="freehand-skills-copied"></a>**A `/bin/sh` wrapper copies the plugin skills into
  `$FREEHAND_HOME/skills` before each turn and then starts `freehand` with `exec`.** Each copy
  replaces the copy of its name, so each turn replaces what the agent changed in a copy. They are
  copies, not links, as for Codex (ADR 0018#codex-skills-are-copies). A copy that fails stops the
  wrapper before the `exec`, so `freehand` does not run with part of a skill.
- <a id="freehand-workspace-not-trusted"></a>**The launch does not trust the workspace.** No
  `projects` key is written, so the workspace `AGENTS.md`, `CLAUDE.md` and `.agents/skills` do not
  load. The key would need the path as the environment resolves it.
- <a id="freehand-bash-is-canonical-bash"></a>**The one native tool `bash` is canonical `Bash`, and
  `tool_names` is `None`.** Freehand has no tool list and no permission check, so `allowed_tools`,
  `disallowed_tools` and `permission_mode` are UNSUPPORTED. `system_prompt` is UNSUPPORTED, because
  a new session writes its `prompt.md` from the file of the package.
- <a id="freehand-own-turn-limit-stays"></a>**Freehand's own limit of 1000 model calls stays.** A
  new headless session takes no `max_turns` setting. `plan` accepts `run_limits.max_turns` and
  `expected_turns`, because each model call opens one generation, and the monitor's cooperative stop
  ends the turn at the limit.
- <a id="freehand-docker-recommended"></a>**Docker is the recommended driver.** Freehand starts each
  command in its own session, so a process that a command starts in the background escapes the
  tempdir sweep, also after a normal exit, but not the sweep of docker. The framework image installs
  `freehand-ai` by default, because it comes from PyPI at an exact pin. Freehand does not run on a
  Windows host: it refuses native Windows, but its `--version` answers there, so
  `FreehandHarness.probe` gives no version and a tempdir run stops at the version probe. `plan`
  refuses docker on a host that is not POSIX (ADR 0010#docker-needs-a-posix).

## Alternatives rejected

- **Copies of the skill files through `config_files`.** The harness cannot read the skill roots
  of the environment, and a skill folder holds more than its `SKILL.md`.
- **A `projects` trust key from the host path.** On macOS the host path `/var` is `/private/var`
  for Freehand, so the key does not match.
- **A setting for the provider key.** The key is a `credential_variables` name of the direct
  route, which ADR 0009 routes.
- **The standard `OPENAI_BASE_URL` name for the endpoint.** A shell that sets it for another tool
  would send the OpenAI key to that tool's host without a word. The kind prefix is the form of
  `GROK_BASE_URL` and `CODEX_BASE_URL`.
- **Azure OpenAI through the LiteLLM route.** Each run then needs a running proxy with an Azure
  model, and the Azure v1 endpoint takes the Bearer key of the OpenAI provider as it is.

## Consequences

- A Freehand bump reads the `--json` lines, the journal records and the suffix of a `bash` result
  again, because the decoder joins all three.
