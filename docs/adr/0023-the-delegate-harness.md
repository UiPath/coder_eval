# 0023. The Delegate harness

## Context

`vendors/uipath/` holds the `delegate` kind, which runs UiPath's Delegate agent through the
`@uipath/delegate-sdk` Node package, behind the `[uipath]` extra (ADR
0002#harness-extra-named-kind). The SDK holds a tenant token, reaches the tenant's backend and
connections, and starts its own tools.

## Decision

- <a id="delegate-one-shot-node"></a>**Delegate is a one-shot Node host per turn.** The runner owns
  the spawn, the deadline, the stall, the interrupt and `stream.jsonl`, as for every `cli` kind. The
  credential is the first stdin line (ADR 0009#cli-credentials-first-stdin-line).
- <a id="delegate-session-resumes-id"></a>**A Delegate session resumes by the id that the host
  reports; no config field sets it.** A config field would make every replicate of a task continue
  one backend conversation.
- <a id="only-offered-skills-reach"></a>**Only the offered skills reach the Delegate SDK.** Before
  it imports the SDK, the host clears the SDK's skill and backend variables and hides the
  desktop-app skill directories. The SDK takes one skills folder and reads only its sub-folders. On
  tempdir each source gives its own skill root, so for two or more, or for one root that is itself a
  skill, the host copies the skill folders into `.coder_eval/delegate/skills/<id>` (ADR
  0018#each-instance-own-home). They are copies, not links, as for Codex (ADR
  0018#codex-skills-are-copies).
- <a id="delegate-has-one-credential"></a>**Delegate reads its credential from the five `DELEGATE_`
  names, and its token also from `DELEGATE_AUTH_TOKEN_FILE`.** They are `DelegateSettings` fields,
  and `DELEGATE_AUTH_TOKEN`, the one marked `CREDENTIAL`, is a model credential; the file setting is
  a path. A bare `AUTH_TOKEN` would become a model credential of the whole registry and stop
  reaching other tasks' containers as a task secret.
- <a id="delegate-token-file-read-each-turn"></a>**Delegate reads `DELEGATE_AUTH_TOKEN_FILE` at each
  turn's launch, and a token in it wins over `DELEGATE_AUTH_TOKEN`.** A run outlives a one-hour
  token, and the session reads the environment once, so only a file that a refresh rewrites keeps a
  long run working. `delegate/launch.py::file_token` holds the file formats.
- <a id="delegate-interop-url-on-local"></a>**On a local environment the Delegate SDK connects to
  `DELEGATE_INTEROP_URL` when it is set; under docker the URL is never sent.** On tempdir parallel
  replicates share the host HOME, and so the SDK's `~/.delegate-sdk/interop.pid`: at `-j 8` one
  replicate of 8 lost its interop mid-turn, and none did with one shared interop that the caller
  starts. Under docker each replicate has its own HOME, and `localhost` is the container, so the URL
  would name nothing.
- <a id="delegate-host-scrubs-credential"></a>**The Delegate host builds `auth` from the credentials
  line only, and deletes the credential names from its environment before it loads the SDK.** It
  deletes both spellings of the five names, because on tempdir the base environment is the host's.
  So no tool that the SDK starts inherits the token; on the local driver this is defense in depth,
  because a process of the same uid can still read the host's start environment (ADR
  0021#credentials-on-stdin-after-ready).
- <a id="delegate-runs-under-docker"></a>**Delegate runs under docker from a read-only mount of a
  host linux-x64 SDK install.** The harness names the install's `node_modules` directory, never its
  parent, as its `vendor_dir` (ADR 0028#vendor-dir-read-only). The SDK ships no linux-arm64 runtime,
  so the container must be `linux/amd64`, and its .NET interop needs ICU, which the framework image
  carries.
- <a id="delegate-contract-enforces-only"></a>**The Delegate contract enforces only the skills, and
  every request sends `enableConnections: false`.** The SDK has no system prompt, permission mode or
  tool filter, so those fields are `UNSUPPORTED`. An eval must not reach the tenant's connections.

## Alternatives rejected

- **Deleting the credential names after `initialize`.** The SDK is loaded by then, and an SDK that
  copies its environment at load would keep them.
- **The SDK's default `enableConnections: true`.** An eval run would reach the tenant's Jira, Slack
  or Teams connections.
- **An `AdapterHarness` around the Delegate host.** It gives no extra protection: the Node host
  holds the token in memory either way.
- **Mounting the Delegate install root.** On a HOME install the root is the user's HOME.
- **A Delegate stage baked into an image.** Every task image that runs Delegate would need it.
- **The Delegate install as an `extra_mounts` convention.** A task's own `extra_mounts` replaces it.
- **The Delegate credential in the exec environment.** A tool of the same uid reads
  `/proc/<host>/environ`.
- **Keeping the bare Delegate credential spelling.** It makes `AUTH_TOKEN` a model credential of
  every task.
- **Re-reading the environment at each Delegate turn.** The process environment never changes
  during a run.

## Consequences

- Under docker, the Delegate token is in no start environment, argv or stored line in the container.
  It stays in the host's memory (`SECURITY.md`, Known residual risks).
- A platform mismatch ends `AGENT_CRASH` with the SDK's message.
- An SDK bump is a host reinstall, not an image rebuild.
