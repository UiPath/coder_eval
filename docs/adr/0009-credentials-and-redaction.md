# 0009. Credentials, secrets and redaction

## Context

coder-eval reads keys and tokens from the shell and from `.env`, gives one of them to the agent,
sends others to a judge, and writes records that a user shares. An environment gets an explicit
`Launch.env`, never the host's ambient environment (arch#rule-policy-host-processes, R06). A stored
`plan.json` is untrusted input (arch#resume). Each leak path has its own guard. `SECURITY.md` lists
what passes every guard.

## Decision

- <a id="settings-pure-two-functions"></a>**`Settings` is pure, and the session builds it from the
  environment once.** Only `load_settings` opens `.env`, with `override=True`, so the file wins over
  the shell, and the redactor holds the `.env` credentials. A harness builds `Launch.env` from the
  instance, never from `os.environ`.
- <a id="one-predicate-names-credential"></a>**One predicate names a credential.**
  `is_credential_name` is true, case-insensitively, for each environment name of a `Settings` field
  marked `CREDENTIAL`, and for each name with a credential suffix
  (`schema/inputs/credentials.py::_CREDENTIAL_SUFFIXES`), plugin credentials included. The registry
  refuses a harness that declares a credential name the predicate does not match, in its
  `HarnessSettings` or in its `credential_variables`.
- <a id="resolution-never-sees-credential"></a>**Resolution never sees a credential-named
  variable.** Resolution, the plan compile and the env layer's expansion read
  `credential_free_environ`; a withheld name resolves as undefined. This is defence in depth, not a
  boundary: a secret under a name such as `MY_DIR` resolves.
- <a id="type-can-hold-credential"></a>**A type that can hold a credential redacts it in its own
  `repr`.** `Settings`, every `HarnessSettings` and `EnvSpec` show each credential value as
  `<redacted>`, so a pytest `--showlocals` traceback prints no key. The fields stay `str | None`.
- <a id="one-chokepoint-runstore-redacts"></a>**One chokepoint in `RunStore` redacts every text
  write.** Every text that the store writes, except `plan.json`, goes through `_write_text` or
  `_append_text`, which redact and then write atomically. A byte copy (`copy_into`, `artifacts/`,
  the preserved workspace) is not redacted.
- <a id="every-log-line-terminal"></a>**Every log line and the terminal are redacted.**
  `RedactingFormatter` redacts the formatted text, traceback included, and colour is added after the
  redaction, so an ANSI code never splits a secret. The CLI root callback wraps `sys.stdout` and
  `sys.stderr` in a redacting stream for the whole process.
- <a id="redactor-holds-run-credentials"></a>**The redactor holds the run's credential values, and
  every writer takes the session's redactor with no default.** It keeps each credential-named value
  that is long enough (arch#values-credentials) and is not all digits, plus its JSON-escaped forms.
  The token shapes `TOKEN_PATTERNS` always apply. `StreamRenderer` redacts before it clips, so a
  secret longer than the clip is still redacted.
- <a id="plan-json-not-redacted"></a>**`plan.json` is not redacted, so it never holds a
  credential.** Its digest is its identity on resume. Before a plan is written, printed or exported,
  `refuse_inline_credentials` refuses a plan with a string or mapping key that the redactor would
  change.
- <a id="cap-never-splits-word"></a>**A cap never splits a word.** Every cap on command output,
  stderr, a crash reason, an error body and a judge preview cuts through `cut_head` or `cut_tail`,
  which move the edge back to a separator, so the redactor sees the whole value.
- <a id="no-credential-value-reaches"></a>**No credential value reaches an argv, a log line or a
  container's own config.** `docker run` sets no credential-named variable: a forwarded name that
  `is_credential_name` matches gets no `--env` flag, and the `docker` client that starts the
  container does not hold its value, so `docker inspect` and `/proc/1/environ` show no secret. Each
  exec gets its overlay and the task secrets (`EnvSpec.secrets`) through one 0600 `--env-file`; the
  overlay wins on a shared name. A BuildKit secret value is only in the environment of the one
  `docker build` call.
- <a id="sandbox-docker-env-passthrough"></a>**`sandbox.docker.env_passthrough` names the host
  variables that a container may receive; a declared harness credential needs no entry, and a
  forwarded credential is of one of two classes.** A model credential
  (`harness/registry.py::model_credential_names`) reaches a container only through a launch: of the
  harness that declares it (ADR 0009#agent-gets-one-credential), or one that reads it from its
  settings for its route. Every other forwarded credential-named variable is a task secret
  (`pipeline/environments.py::task_secrets`), which reaches every exec: the agent, `pre_run`,
  `post_run` and the grade commands. A detached grade forwards no variable, so it has no task
  secret. A plain variable enters by name (`--env NAME`). The two classes hold under coder-eval's
  docker driver only: a Harbor export writes every name into the task (`SECURITY.md`).
- <a id="agent-gets-one-credential"></a>**The agent gets one credential, through its launch, with no
  fallback.** On a direct route, or for a harness that reads no route, the agent gets the first
  variable of `HarnessContract.credential_variables` that the host environment holds, on every
  driver (`harness/launch.py::inherited_credentials`); each later one is blanked. An adapter harness
  gets it as ADR 0021#credentials-on-stdin-after-ready says, and a CLI harness in its exec
  environment. A CLI harness whose process reads its own credential from the harness's
  `HarnessSettings` declares no `credential_variables` (ADR 0009#cli-credentials-first-stdin-line).
  A refused credential fails with `AGENT_AUTH_ERROR`. A harness that picks its provider from the
  model name declares the key of its default provider: Pi and OpenCode declare `OPENROUTER_API_KEY`.
- <a id="cli-credentials-first-stdin-line"></a>**A CLI harness whose process reads its own
  credential gets it as the first stdin line, which is never stored.** The values come from a
  `CREDENTIAL` field of the harness's `HarnessSettings`. `CliLaunch.credentials` is written as one
  `{"type": "credentials", "values": …}` line before `CliLaunch.stdin`, and it is never teed into
  `stream.jsonl` and never in a `repr`. The exec environment would put it in `/proc/<pid>/environ`,
  which any process of the agent's uid reads.
- <a id="key-endpoint-host-setting"></a>**An endpoint that gets a key is a host setting, never a
  task field.** coder-eval gives no task field for the endpoint of an agent's model calls, because a
  stored file must not choose the host that gets the key. The Codex, Grok Build and Freehand
  preflights check theirs with `kernel/base_url.py::base_url_problem`. The backlog records one open
  gap, `claude_settings` ([Defects](../design/backlog.md#defects)). For a judge's stored route, ADR
  0009#evaluate-stored-plan-refuses holds the same reason.
- <a id="bedrock-region-aws-region"></a>**A Bedrock region is an AWS region.** A stored route must
  not choose the host that gets this host's bearer token, so `AWS_REGION_PATTERN` admits only an AWS
  region or `""`.
- <a id="evaluate-stored-plan-refuses"></a>**`evaluate` of a stored plan refuses a route that can
  choose a host.** Under `RecordedTrust`, a LiteLLM judge route with a `params` key outside
  `RECORDED_ROUTE_PARAMS`, or a `model` or `small_model` that may name a host, is refused, even with
  `--allow-recorded-commands`. `evaluate` grades with the credential-free view and a redactor that
  keeps the shell's values, and the consent line names keys and variables, never a value or a host.
- <a id="live-recording-scrubbed-beside"></a>**A live recording is scrubbed beside the redactor.** A
  live stream becomes a fixture only through `record_stream` and
  `coder_eval.testing.scrub.scrub_stream`. The unit suite re-checks every committed stream through
  `refuse_leaks_in`. The leak gate raises `LeakError`, never a bare `assert`, which `python -O`
  strips.

## Alternatives rejected

- **Import-time `load_dotenv(override=True)` and a module singleton.** Every test depends on import
  order.
- **`pydantic.SecretStr` for the credential fields.** It changes every reader, for a defect of
  display only.
- **A silent fallback to the next credential.** It bills a key without the user knowing.
- **A denylist of destination kwargs.** The next LiteLLM kwarg that chooses a host stays open.

## Consequences

- A new credential is marked `CREDENTIAL` or named by the suffix rule.
- A new text write goes through the store's chokepoint.
- A new live fixture goes through `record_stream` or not at all.
