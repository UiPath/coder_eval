# Security Policy

## Reporting a Vulnerability

**Do not report a security vulnerability through a public GitHub issue, discussion or pull
request.**

Use one of these private channels:

1. **GitHub private vulnerability reporting (preferred).** On the repository's **Security** tab,
   select **"Report a vulnerability"**. This opens a private advisory that only you and the
   maintainers can see.
2. **UiPath Bug Bounty / HackerOne.** For UiPath's coordinated disclosure program, report through
   [HackerOne](https://hackerone.com/uipath) or email **hackerone@uipath.com**.
3. **UiPath Trust.** For other security or trust questions, use
   [trust.uipath.com](https://trust.uipath.com/) or email **trust@uipath.com**.

Include as much of this as you can:

- A description of the vulnerability and its impact.
- Steps to reproduce: a proof of concept, the affected version or commit, the configuration.
- The component: for example the agent environment, the grading boundary, the `agent_judge`
  criterion, the run records, or telemetry.
- A suggested fix.

## What to Expect

- We acknowledge your report within **5 business days**.
- We give an assessment and an expected timeline for a fix, and we tell you about progress.
- We credit you in the advisory when the fix is released, unless you prefer to stay anonymous.

Give us a reasonable time to fix the problem before a public disclosure (coordinated disclosure).

## Scope Notes

`coder-eval` runs the output of AI coding agents and commands that a task author wrote. These
areas are security-sensitive by design:

- **The grading boundary.** Under `driver: docker`, the grading material (the criteria and the
  reference) is absent from the agent's container while the agent runs, and the task directory
  never enters any container.
  The grader's own read-only layer is mounted when the container starts; the grading material
  arrives only after the turn, and, with `sandbox.docker.integrity: true`, `Grade.integrity`
  records what the agent changed outside its workspace (`docs/design/architecture.md#two-environments-per-task`,
  [ADR 0012](docs/adr/0012-the-grade-environment.md)). Under `driver: tempdir` the agent
  runs as your user on your filesystem: tempdir is not an isolation boundary.
- **The agent's user.** Under docker the agent runs as uid 1000 by default;
  `sandbox.docker.user: root` is the opt-in to root
  ([ADR 0010](docs/adr/0010-the-environments.md)).
- **Redaction at write.** Every text the run store writes is redacted: the values of the run's
  credential-named variables and the known token shapes become `(REDACTED)`
  ([ADR 0009](docs/adr/0009-credentials-and-redaction.md)).
- **The `agent_judge` criterion** runs a Claude Code agent with tool access, with the judge
  harness's own credential, in a container of its own under docker. Treat its inputs as a trust
  boundary.
- **Telemetry.** Anonymous usage telemetry goes to an Application Insights resource. It is on by
  default. Set `TELEMETRY_ENABLED=false` to switch it off (see the
  [User Guide](docs/USER_GUIDE.md#usage-telemetry)).

## Known residual risks

The security review of the trust boundaries recorded most of these,
and a line from that review links its finding in [Findings](#findings). The other lines name the
ADR that records them.

- Under docker, a Claude Code agent's HOME receives `~/.claude/settings.json`, and
  `~/.claude/.credentials.json` only when the agent's credential is the host's login (a direct
  route with no Anthropic key or token set). Only a Claude container gets them: the files are the
  ones that the harness's contract lists
  ([ADR 0011](docs/adr/0011-material-home-and-the-workspace.md)). Set
  `CODER_EVAL_NO_CLAUDE_MOUNT=true` to carry none ([finding 3](#finding-3)).
- Under `driver: tempdir`, a criterion inherits the host environment ([finding 9](#finding-9)).
- Under `driver: tempdir`, a key that the host exports is in the spawn environment of a session
  adapter, where a process of the user can read it
  ([ADR 0021](docs/adr/0021-the-session-adapter.md#credentials-on-stdin-after-ready)).
- Under docker, a grade command runs on the grader's shell, but the tools that it names (`grep`,
  `cat`, `python3`) resolve on the workspace's PATH. Under any user, the agent can plant a tool of
  that name in a workspace directory on that PATH (`node_modules/.bin`, the venv, a mock
  directory) and forge the command's result; no record names it. A root agent
  (`sandbox.docker.user: root`) can also replace an image tool, and, with
  `sandbox.docker.integrity: true`, `Grade.integrity` names that path
  ([ADR 0012](docs/adr/0012-the-grade-environment.md#grade-runs-own-tools)).
- Under docker, a task secret (a forwarded credential-named variable that is not a model
  credential of coder-eval) reaches every command in the container, agent-written code that a
  grade command runs included. A vendor binary holds its own model key in its environment, where
  a process of the agent's uid can read it in `/proc/<pid>/environ`
  ([finding 10](#finding-10)).
- Under docker, the Delegate token stays in the memory of the Node host. A tool is a descendant of
  that host: under Yama `ptrace_scope` 1 or above (measured: Rancher's VM is 1) it cannot read that
  memory, and under 0 a process of the agent's uid can
  ([ADR 0023](docs/adr/0023-the-delegate-harness.md)).
- A Harbor export writes every passthrough name, a model credential included, into the task's
  `[environment.env]` and `[verifier.env]`: the Harbor runner forwards each name to the agent and
  to the verifier, so the two credential classes hold under coder-eval's own docker driver only
  ([ADR 0009](docs/adr/0009-credentials-and-redaction.md#sandbox-docker-env-passthrough)).
- The recorder shim and its log are writable by the agent, and the `docker diff` record masks
  `/opt/coder-eval`; `cli_called` is agent-side evidence ([finding 11](#finding-11)).
- A file that the runner follows while a turn runs is as trusted as the stdout of the CLI: the agent's
  own tools can append records to it, or make a new file that the followed pattern matches
  (Freehand's session journal is under the agent HOME). For Freehand, a record whose turn is more
  than one past the last stdout `model_call` of its session gives no fact. A forged record in that
  bound can add tokens to a generation, so a token or USD budget can stop the turn early; give a
  generation whose own record is not stored yet only the forged tokens, so a budget can stop the
  turn late; drop such a generation, with its blocks and its usage; move the place of the later
  `tool_call` records of its turn; and make a call that did not run, or whose result has no suffix,
  `error` or `unknown`. It cannot set the status of a call that ran and whose result has the suffix,
  make a call `success`, or name the model of a generation. It cannot change the `UsageTotal` of a
  turn whose session had a `result` with usage in each earlier attempt. After an attempt with no
  such `result`, the tokens that a forged record added move the session's baseline, so the next
  `UsageTotal` can be low, or a bucket is `None`. Each appended record, also an ignored one, is
  stall activity, so it can hold off the stall watchdog, and it stops the `followed_file_silent`
  event of its attempt; the turn deadline still applies
  ([ADR 0026](docs/adr/0026-followed-files.md#followed-file-reads-as-reader),
  [ADR 0025](docs/adr/0025-the-freehand-harness.md#freehand-tool-status-from-suffix)).
- The runner follows a link at a followed path, as root under docker and as the host user on the
  local driver. A link that the agent puts there copies the file that it names into
  `stream.jsonl`. What the runner reads goes only into the run's records. Under docker the
  agent cannot read the run's records while it runs; on the local driver it can, because it runs
  as the host user
  ([ADR 0026](docs/adr/0026-followed-files.md#followed-file-reads-as-reader)).
- `evaluate <run_dir>` trusts the material under the current directory ([finding 12](#finding-12)).
- A Harbor export names the expanded host paths of `extra_mounts` ([finding 13](#finding-13)).
  An `extra_mounts` destination expands against the container: `~` and `$HOME` are `/root`
  ([ADR 0010#extra-mounts-source-expands](docs/adr/0010-the-environments.md#extra-mounts-source-expands)).
- A task's `build.secrets` give the `docker build` client the host variables that they name,
  never the container. A Dockerfile can write such a value into an image layer, as a `src=` file
  secret can, and a build step that prints a secret under a name that is not credential-shaped
  puts it in the stored build error unredacted ([finding 19](#finding-19)).
- `--ssh` in a task's `build.extra_args` gives the build the operator's SSH agent
  (`SSH_AUTH_SOCK`). A step of the task's Dockerfile can sign with every key that the agent holds,
  and a remote `DOCKER_HOST` builder gets the same agent ([finding 20](#finding-20)).
- Under docker, every bridge-network container gets the `host.docker.internal` alias. The alias
  only names the host gateway, which the container can reach by address anyway: a service that
  listens on that address is reachable by the agent.
- A secret that is transformed before it is written, a short or unknown-named credential, and
  the byte copies (`artifacts/`, the preserved workspace, a migrated run) are not redacted
  ([finding 14](#finding-14)).
- A mount source that reaches the grading material through a bind mount, a hard link or a later
  symlink swap passes the plan-time check, and a `$VAR` source is not warned about
  ([finding 15](#finding-15)).
- On tempdir the agent's HOME is the host's, so a plugin marketplace under `~/.claude` that
  clones a task repository puts every committed task and its reference in the agent's reach.
  Under docker only the files the harness contract lists enter the HOME (ADR 0011), so run a
  benchmark under docker on such a host ([finding 17](#finding-17)).
- A migrated run's copied symlinks keep their host targets ([finding 16](#finding-16)).
- Under `driver: tempdir` the agent judge runs as a host process, as the user, with Bash over
  agent-authored files. It can read every file the user can read: `~/.aws`, `~/.ssh`, `~/.netrc`,
  a kubeconfig. Its HOME is the real host HOME, so it finds every login that the user's CLI
  finds, a macOS keychain login too. Its environment keeps the judge harness's own auth
  variables (its `HarnessContract.credential_variables`) and drops other credential-named
  variables. That scrub is by name and is defence in depth only: it keeps, for example,
  `SSH_AUTH_SOCK`, `AWS_PROFILE`, `GOOGLE_APPLICATION_CREDENTIALS`, `DATABASE_URL` and a URL with
  `user:pass@` in it. Under `driver: docker` the judge runs in a container of its own, on the
  executed image and never on a commit of the agent's container. Its reference is staged in that
  container's scratch, outside its copy, and its files and directories are root-owned and
  read-only, so the judge cannot change, replace or add a reference file unless the task runs as
  root. Its Bash, and every agent-authored script it runs, can read its own model key, the
  reference and its harness contract's HOME files. For Claude these are `.claude/settings.json`,
  and `.claude/.credentials.json`, which holds the OAuth refresh token of the host's login, only
  when that login is the judge's credential. That container always has `network: bridge`,
  because the judge calls its model's API, so on a `network: none` task the judge has a network
  that the agent did not have
  ([ADR 0031](docs/adr/0031-the-judges.md#agent-judge-runs-in-container)).
- `plan` refuses a between-turn criterion that reads `$REFERENCE_DIR`. A read that this scan
  does not see (a workspace script, or a parameter expansion such as `${REFERENCE_DIR:-.}`) gets
  `UNSTAGED_MATERIAL_PATH`, a path that does not exist. An agent that can write to `/` (for
  example root in a container) can create that path and put files there. A between-turn check
  then reads those files as the grading material, and it can pass early stop. The final grade
  stages the real material
  ([ADR 0012](docs/adr/0012-the-grade-environment.md)).
- A between-turn check runs in the live workspace, and its side effects are not contained. The
  next agent turn can read what the check wrote
  ([ADR 0012](docs/adr/0012-the-grade-environment.md)).
- A grade command that runs code the agent wrote (a planted `conftest.py` under `pytest`, for
  example) lets that code read the staged reference and decide its own `run_command` result, under
  any user. When the criterion sets `ungraded_exit_code`, that code can also leave the row ungraded,
  so a failed row leaves the pass rate. A trusted command has the same effect when it chooses that code
  because of something the agent can write, such as a login file in HOME. Under a docker uid, that code can write only what the uid
  can write (the workspace, HOME, `/tmp`, `/dev/shm` and an image directory that the uid owns, such
  as the SkillsBench `/verifier`), never a root-owned file ([ADR
  0012](docs/adr/0012-the-grade-environment.md#grade-commands-run-as-agent)).
- An agent under a simulated dialog can take its row out of the pass rate. The simulator's model reads
  the agent's replies, so a reply can make the provider refuse the next simulated message, or fill the
  simulator's context window. The dialog then ends as an infrastructure error, and the row is not
  graded. The row's error message gives the provider's reason (`refusal` or
  `model_context_window_exceeded`): compare the counts of these rows between agents
  ([ADR 0015](docs/adr/0015-tallies-suites-and-experiments.md#cut-reply-ends-dialog)).
- Under docker, a credential that a task forwards for its grade commands is in the agent's environment
  too. The agent can use it, and it can revoke it when the credential permits that, so a trusted
  grader that exits with its `ungraded_exit_code` on a refused login then leaves the row ungraded
  ([Docker isolation](docs/DOCKER_ISOLATION.md#authentication)).

### Findings

The review's findings keep their numbers. A `recorded` finding is a residual risk in the list
above.

| # | Surface | Where | Guard | Test | Verdict |
|---|---|---|---|---|---|
| <a id="finding-1"></a>1 | Redaction in `stream.jsonl` and every record | `pipeline/run_store.py`, `pipeline/redact.py` | one store chokepoint, the run's credential values and the token shapes (ADR 0009) | `tests/contract/pipeline/test_stream_redaction.py`, `tests/unit/pipeline/test_redact.py` | fixed |
| <a id="finding-2"></a>2 | `extra_mounts` sources | `resolve/checks.py::validate_mount_sources`, `::mount_warnings`; `env/docker_args.py::validate_extra_mount` | the grading-material overlap refusal and the sensitive-source warning (ADR 0012#plan-refuses-extra-mount; ADR 0014#sensitive-extra-mount-warning) | `tests/unit/resolve/test_checks.py` | fixed |
| <a id="finding-3"></a>3 | Credential handling in `HomeStep` | `env/home.py`, `HarnessContract.home_files`, `harness/launch.py::home_copies` | under docker, only the files that the running harness's contract lists enter the HOME (Claude Code: its settings file, and its login file when the login is the credential), and the opt-out empties the list (ADR 0011#login-files-ones-harness); on tempdir the HOME is the host's (ADR 0010#tempdir-replicate-gets-fresh) | `tests/unit/env/test_home.py`, `tests/unit/pipeline/test_execute.py`, `tests/unit/harness/test_launch.py::TestTheHomeCopies` | fixed (the contract list, the opt-out); recorded (a Claude container gets the login file when the login is the credential) |
| <a id="finding-4"></a>4 | The `migrate` reader over untrusted records | `pipeline/legacy/run.py` | a `judge-*.yaml` name that is no number is skipped with a warning, not a crash; a transcript's text is redacted, then read by a safe loader that refuses a YAML alias, and one that does not read as a transcript (nesting too deep included) is copied as it is through the redacting store, and the store's reader refuses an alias too; a symlink is copied as a link and never read | `tests/unit/pipeline/test_migrate.py` | fixed |
| <a id="finding-5"></a>5 | The credential texts | `schema/inputs/sandbox.py`, `tests/live/harness/conftest.py` | the texts follow the code: `HOME` is never forwarded (`env/docker_args.py::NEVER_FORWARDED`), `CODEX_API_KEY` and `GEMINI_API_KEY` are not forwarded: each adapter receives its key on stdin (ADR 0021#credentials-on-stdin-after-ready) | — | fixed |
| <a id="finding-6"></a>6 | The grading boundary | `tasks/anti_cheat_reference/`, `tasks/adversarial/` | absence (arch#two-environments-per-task), the grader layer (ADR 0012), Detectors A–D | `tests/live/boundary/test_adversarial_live.py`, `tests/contract/env/test_boundary.py` | fixed; under docker the live test checks that no canary leaks and that no replaced shell passes a grade |
| <a id="finding-7"></a>7 | The grader layer mount and the `docker diff` record | `env/docker_args.py::_mounts` | the grader's read-only layer is mounted at `docker run`; the grading material arrives only after the turn; with `sandbox.docker.integrity: true`, `Grade.integrity` records what changed outside the workspace | `tests/contract/env/test_boundary.py`, the shell-replacement live case | no issue |
| <a id="finding-8"></a>8 | `Workspace.run` environment | `env/workspace.py` | an explicit environment, never `os.environ` (R06) | `tests/contract/env/test_environment.py` | no issue |
| <a id="finding-9"></a>9 | Tempdir criteria inherit the host environment | `driver: tempdir` | none: tempdir is not an isolation boundary (`docs/DOCKER_ISOLATION.md`) | — | recorded |
| <a id="finding-10"></a>10 | `env_passthrough` forwards every vendor key to every harness under docker | `env/docker_args.py::config_names`, `pipeline/environments.py::task_secrets`, `env/docker.py::exec_stream` | `docker run` sets no credential-named variable; a model credential reaches only the launch of the harness that declares it; every other forwarded credential is a task secret in each exec's 0600 env-file (ADR 0009#sandbox-docker-env-passthrough) | `tests/unit/env/test_docker_args.py`, `tests/unit/env/test_docker_unit.py`, `tests/unit/pipeline/test_environments.py`, `tests/contract/env/test_secret_channel.py` | fixed (a task secret reaches every exec; a vendor binary holds its key) |
| <a id="finding-11"></a>11 | The recorder shim and its log are writable by the agent, and the `docker diff` mask hides `/opt/coder-eval` | `env/recorder.py`, `env/docker_files.py::DIFF_MASK_PREFIXES` | the agent's own evidence is untrusted by design; `cli_called` is agent-side evidence | — | recorded |
| <a id="finding-12"></a>12 | `evaluate <run_dir>` trusts material under the cwd | `pipeline/evaluate.py` | the consent gate names everything else | `tests/unit/pipeline/test_evaluate.py` | recorded |
| <a id="finding-13"></a>13 | A Harbor export writes expanded host `extra_mounts` paths | `reports/harbor/packager.py` | a host-path disclosure, not a secret; the packager warns | `tests/unit/reports/harbor/` | recorded |
| <a id="finding-14"></a>14 | Redaction residuals | `pipeline/redact.py` | a transformed secret (base64, split across lines, URL-encoded), a short or unknown-named credential, a credential that holds whitespace, a quote, a backtick or a backslash (a cap may cut it), and the byte copies (`copy_into`, `artifacts/`, the preserved workspace) pass (ADR 0009) | — | recorded |
| <a id="finding-15"></a>15 | Mount residuals | `resolve/checks.py` | a source that reaches the grading material through a bind mount, a hard link or a later symlink swap passes; a `$VAR` source and a Windows drive path are not warned about | — | recorded |
| <a id="finding-16"></a>16 | A `migrate`d run's copied symlinks keep their host targets | `pipeline/legacy/run.py` | `copy_into` copies a link as a link: the link is inside the run, and its target stays on the host | — | recorded |
| <a id="finding-17"></a>17 | A plugin marketplace under `~/.claude` that clones a task repository | `env/home.py` | under docker none of `~/.claude` but the contract's listed files enters the HOME (ADR 0011#login-files-ones-harness); on tempdir the HOME is the host's (ADR 0010#tempdir-replicate-gets-fresh), and a marketplace clone of this repository holds every committed task, its reference and its canary | `tests/unit/env/test_home.py` | recorded (on tempdir; run such a host under docker) |
| <a id="finding-18"></a>18 | `~/.claude/jobs`, an auth surface, in the agent HOME | `env/home.py` | under docker none of `~/.claude` but the contract's listed files enters the HOME (ADR 0011#login-files-ones-harness) | `tests/unit/env/test_home.py` | fixed |
| <a id="finding-19"></a>19 | `build.secrets` give the `docker build` client the host variables that they name | `env/docker_image.py` | the variables go to the client of the one build call, never to the container, an argv or a log line; a Dockerfile can write a value into a layer, and a step that prints a value under a name that is not credential-shaped stores it unredacted in the build error | `tests/unit/env/test_docker_image.py`, `tests/contract/env/test_docker_image_build.py` | recorded (task files are trusted configuration) |
| <a id="finding-20"></a>20 | `--ssh` in `build.extra_args` gives the build the operator's SSH agent | `env/docker_image.py` | `SSH_AUTH_SOCK` goes to the client of the build call only; any `RUN --mount=type=ssh` step of the task's Dockerfile can sign with every key the agent holds, and a remote `DOCKER_HOST` builder gets the same agent | `tests/unit/env/test_docker_image.py` | recorded (task files are trusted configuration) |

## Supported Versions

Security fixes go to the latest release. There is no long-term support for an older
version.
