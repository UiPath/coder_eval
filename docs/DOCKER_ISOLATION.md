---
description: >-
  Run each Coder Eval task in its own fresh Docker container: the grading
  boundary by absence, the read-only grader layer, grade_isolation, pinned
  agent images, and custom images for task-specific dependencies.
---

# Docker Isolation

Run each evaluation task in its own fresh container. The container isolates the agent from the
host, and the image pins the agent runtime.

## When to use

Set `sandbox.driver: docker` on a task, or pass `--driver docker` on the CLI. `--driver` is a
short alias for `-D sandbox.driver=docker`. Use the docker driver when you want:

- **Isolation from the host.** The agent's commands cannot reach host files outside the
  mounts that the run makes.
- **A pinned toolchain.** The framework image holds Node, Python 3.13 with pip and uv,
  build-essential, curl, git and the five vendor CLIs at pinned versions: Claude Code, Pi,
  OpenCode, Codex and Freehand. `make docker-image INSTALL_GROK=1` also installs a pinned,
  checksummed `grok` for Grok Build; the default image has no `grok`. Results do not drift when
  the host changes.
- **A grading boundary.** The grading material is not in the container while the agent runs
  (see [The grading boundary](#the-grading-boundary)).

The image holds the vendor CLIs and **nothing of coder-eval**. The host runs coder-eval. It
starts the container, runs every command with `docker exec`, and moves files with `docker cp`.
All policy stays on the host: the plan, the turn loop, the caps, the grade and the records.

The `tempdir` driver is not a security boundary. Under `tempdir` the agent's commands share
the host's network, process table and filesystem. It also uses your HOME and your skill folders
as they are: nothing is copied, and the agent can change them. Use docker for runs
you want to compare.

## One-time setup

```bash
make docker-image      # the framework image coder-eval-agent:<version>, also tagged :latest
make docker-runtime    # the relocatable kit coder-eval-runtime:<version>, for a task's own base image
```

Neither build needs credentials. The default image for a task is
`coder-eval-agent:<version>`, the version of the framework (`coder_eval.__version__`).

## Running a task in Docker

```bash
# One task
coder-eval run path/to/task.yaml --driver docker

# Every task under tasks/
coder-eval run --driver docker
```

Or set it in the task YAML:

```yaml
sandbox:
  driver: docker
  docker:
    network: bridge         # "none" for a sealed run, "host" to share the host's network
    image: my-custom:tag    # override the default image
```

`network: host` shares the host's network namespace, so a proxy that listens only on the host
loopback is reachable (see [Authentication](#authentication)). Host networking also exposes the
host's loopback services to the agent's commands. On Docker Desktop, it needs the
host-networking option.

The docker fields are in the generated reference:
[`DockerDriverConfig`](TASK_REFERENCE.md#dockerdriverconfig),
[`DockerBuildConfig`](TASK_REFERENCE.md#dockerbuildconfig) and
[`ResourceLimits`](TASK_REFERENCE.md#resourcelimits).

<a id="boundary"></a>

## The grading boundary

The rule is a boundary **in time**. While any agent process can be alive, the grading material
is not in the agent's environment. The grading material is `task.yaml`, the criteria, the
reference solution and the dataset row. The task directory never enters the container: the grade
gets only the declared reference.

<a id="architecture"></a>

One [replicate](GLOSSARY.md#replicate) goes through these steps in one container:

1. The builder prepares the workspace: templates, packages, mock directories, recorder shims,
   the staged plugins (a read-only mount of the run's skill tree) and the agent's HOME. `pre_run`
   runs here, with no copy of the task directory.
2. The agent runs its turns.
3. The runner reaps the agent's process group. Then `sweep()` kills every process that is
   still alive in the container. A sweep that could not run (the container died, or `ps` failed)
   leaves the replicate executed and not graded, and the run exits 1; its execution and
   trajectory records and their cost are kept.
4. The runner copies the reference in, read-only, to a private path outside the workspace.
   `$REFERENCE_DIR` points at the copy. `$PLUGIN_DIRS` names the staged plugin folders.
5. The checkers run.
6. The runner removes the reference copy. Then `post_run` runs, and a second sweep follows a
   non-empty `post_run`. If the copy cannot be removed, `post_run` does not run.

Docker cannot add a mount to a running container, but it can `docker cp` into one. Thus the
material arrives by copy, after the sweep. The authored material on the host is never mounted,
so the agent cannot write to it.

### `grade_isolation`

`sandbox.docker.grade_isolation` selects where the grade runs:

- **`same`** (default). The grade runs in the execute container, after the reap and the sweep.
  This costs no second container. It does not protect against a process that survives the
  sweep. The sweep reports what it killed (`swept_pids` in the `reap_done` event in
  `stream.jsonl`), and `max_pids` bounds how many processes the agent can start.
- **`fresh`**. The runner commits a snapshot of the container and grades in a new container
  from it. Nothing that the agent started can run there. Use it for untrusted or adversarial
  agents. It costs an image commit and a container start per replicate.

### The grader layer

An agent that runs as root (`sandbox.docker.user: root`) can replace
`/bin/sh`, `cat` or `python`, or edit a shell profile, before the grade runs. A snapshot carries such a change, so `fresh` does not
remove it.

The grader layer closes this for the framework's own reads. It is a pinned static `busybox`,
copied once per host into the docker volume `coder-eval-grader-<version>`. Every container
mounts it read-only at `/opt/coder-eval/grader`. A read-only bind mount holds against root.
The file checkers read, list and test paths through this layer. The shell that runs a
`run_command` [criterion](GLOSSARY.md#criterion) is the grader's shell. Every tool that a task-authored command names (`grep`, `sed`, `pytest`,
`npm test`) runs on the workspace's own toolchain, because that is what the criterion tests. The
grader layer is not on the command's PATH, so a GNU option such as `grep --include` works.

### The integrity record

With `sandbox.docker.integrity: true`, the runner starts `docker diff` after the sweep. The
copy-in and the file reads run while it runs; a criterion command waits for it, so what a
command writes is not in the record. The grade records every
changed path outside the workspace, the mounts and the known scratch paths. This list is
[`Integrity`](RECORD_FORMAT.md#integrity) on each line of `grades.jsonl`. It is a fact, not a
verdict: a task that installs packages in `pre_run` sees its own changes there. To fail a task
on such a change, set the field and add a criterion over the record.

Without it, `Integrity` is `null`, and a grade does not wait for the diff, which can take
seconds on a busy daemon. A detached grade (`run --resume`, `evaluate`) records `null`, because
its container is not the one the agent ran in.

Under `driver: tempdir` there is no grader layer and no diff. `Integrity` is `null`, because
nothing measured it.

### Grading a finished run again

`coder-eval evaluate <run_dir>` and `coder-eval run --resume` start a new container from the
**recorded image**, over the stored `artifacts/` workspace. They refuse an image whose digest
differs from the recorded one. `--allow-host-grading` grades the row on this host instead. Such
a grade can differ from the run, and the record says so: the
[`Grader`](RECORD_FORMAT.md#grader) entry of the grade is stamped as graded on the host.

## Using a pre-built custom image

When your tasks need extra tools, extend the framework image once and point the tasks at the
result. For a task whose Dockerfile cannot move to Debian, use
[the runtime kit](#tasks-that-bring-their-own-base-image-the-runtime-kit-coder-eval-runtime) instead.

```dockerfile
FROM coder-eval-agent:<version>
RUN apt-get update && apt-get install -y --no-install-recommends custom-tool \
    && rm -rf /var/lib/apt/lists/*
```

```bash
docker build -t my-team/image:latest .
```

The framework image sets `SHELL ["/bin/bash", "-c"]`, and an image built `FROM` it inherits it, so
its `RUN` lines run under bash and `set -o pipefail` works. Set your own `SHELL` to change that.

**Declare the versions that the image bakes in.** An image may write a flat JSON object of name
to version at `/etc/coder-eval/image-versions.json`. Each run reads it before the build and
records it in `execution.json` as `environment.versions.image_versions`, and the task's
`environment_info` shows it as `image_versions`. A missing or unreadable file (the image's `USER` reads
it), or the empty object `{}`, records nothing. A directory, or a file that is not an object of string to
string, records nothing and logs a warning. Write it with `python3`;
the framework image has no `jq`:

```dockerfile
RUN mkdir -p /etc/coder-eval && python3 -c 'import json, sys; json.dump({"flow-sdk": sys.argv[1]}, open("/etc/coder-eval/image-versions.json", "w"))' "$(cat /opt/x.version)"
```

Select the image in the task YAML:

```yaml
sandbox:
  driver: docker
  docker:
    image: my-team/image:latest
```

Or select it from the CLI. The CLI value wins over the YAML:

```bash
coder-eval run task.yaml -D sandbox.docker.image=my-team/image:latest
```

The repository has a worked example. `tasks/byod_smoke_test.yaml` runs against an image built
from `templates/byod_smoke_test/Dockerfile`. That image adds a marker file, and the task's
criterion checks for the file. BYOD here means "Bring Your Own Docker". It is not related to
[Bring Your Own Dataset](DATASETS.md).

```bash
make docker-image                                                   # the base image first
docker build -t byod-custom-image:0.1.0 templates/byod_smoke_test/  # then the derived one
coder-eval run tasks/byod_smoke_test.yaml
```

coder-eval does not check a version label on the image. The harness version is probed inside
the container when the replicate starts, and each harness refuses a CLI outside its supported
range (see [Run-Limit Parity](agents/HARNESS_PARITY.md#how-each-harness-reports)).

### Troubleshooting custom images

| Symptom | Cause and fix |
| --- | --- |
| `could not pull <image>: ... pull access denied`, or, for a task Dockerfile, `failed to build the docker image from <dockerfile>: ...` | The image, or the base image in the Dockerfile's `FROM` line, is not built on this host, and Docker cannot pull it. Docker reads a tag that it does not have locally as a remote name, so the error is about a pull. Run `docker images` to see what is there. Build the base with `make docker-image`, then build your image again. |
| `harness '<kind>' did not report its version, ...` | The harness CLI is not in the image, or its version command failed. The replicate ends `BUILD_FAILED`. Build your image `FROM coder-eval-agent`, or copy [the runtime kit](#tasks-that-bring-their-own-base-image-the-runtime-kit-coder-eval-runtime) into it. |
| `harness '<kind>' reports version '<v>', which is outside the range ...` | The image has a harness CLI version that the harness does not support. The replicate ends `BUILD_FAILED`. Build the base again with `make docker-image`, then build your image again with `docker build --no-cache`. |
| `the run executed in image <a> but this grade would run in <b>` | You rebuilt the image under the same tag after the run, and a later grade (`evaluate <run_dir>` or `run --resume`) found another digest. Grade in the recorded image, or pass `--allow-host-grading` to grade on this host (see [Grading a finished run again](#grading-a-finished-run-again)). |

## Building the image from a task Dockerfile

A task can ship its own `Dockerfile`. coder-eval builds it before the run:

```yaml
sandbox:
  driver: docker
  docker:
    dockerfile_path: ./environment/Dockerfile   # relative to the task YAML
```

```dockerfile
# environment/Dockerfile
FROM coder-eval-agent:latest
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils
RUN pip install --no-cache-dir PyMuPDF==1.24.10
COPY input/ /root/input/
```

Behaviour:

- **Path resolution.** `dockerfile_path` is resolved against the task YAML's directory when the
  task loads.
- **Overrides `image`.** When `dockerfile_path` is set, it wins over `image`.
- **Build context.** The context is the Dockerfile's parent directory, so a relative `COPY`
  resolves.
- **Caching.** The image tag is `coder-eval-task-<task_id>:built`. A repeat run of the same task
  reuses the layer cache.
- **The entrypoint does not matter.** The container always starts as a bounded `sleep` (the
  task's `run_limits.task_timeout` plus 2 hours, or 12 hours) under `docker run --init`, so a
  container whose host process died stops by itself. The bound starts when the container
  starts, and the timeout starts at the first turn, so the margin holds the whole build and
  `pre_run` before the deadline, and the grade and `post_run` after it. A replicate whose slow build or slow grade goes past the bound can lose its
  container. Then no grade is recorded: the row stays ungraded, `grade.log` gives the reason,
  and `run --resume` grades it again. A `CMD` or `ENTRYPOINT` in the task Dockerfile has no effect.
- **A failed build.** The replicate ends `BUILD_FAILED`. Its `execution.json` carries the error
  with the end of the build output. See [`ExecutionError`](RECORD_FORMAT.md#executionerror).

### Tasks that bring their own base image: the runtime kit (`coder-eval-runtime`)

A task Dockerfile that extends `coder-eval-agent` runs on Debian. That breaks a task whose
Dockerfile was written for another base, for example a Fedora recipe that uses `dnf`. To keep
the task's own base, copy the runtime kit into it. Build the kit first with
`make docker-runtime`.

```dockerfile
FROM fedora:41                 # the task's own base, kept as written
RUN dnf -y install ...         # the task's own recipe
COPY --from=coder-eval-runtime:latest /opt/coder-eval /opt/coder-eval
COPY --from=coder-eval-runtime:latest /etc/profile.d/coder-eval.sh /etc/profile.d/coder-eval.sh
```

The kit (`docker/Dockerfile.runtime`) holds Node and the Claude Code, Pi, OpenCode and Codex
CLIs under `/opt/coder-eval`, and a profile script that puts them on the PATH. It also holds the
Python and the vendor SDKs that the session adapters run, off the PATH. It holds nothing of
coder-eval. The task's python3 comes from the task image. The kit is **glibc only**: it runs on
Debian, Ubuntu, Fedora and RHEL, but not on musl or Alpine.

### Customizing the build (`docker.build`)

```yaml
sandbox:
  driver: docker
  docker:
    dockerfile_path: ./environment/Dockerfile
    build:
      args:                          # -> --build-arg KEY=VALUE
        PKG_VERSION: "1.2.3"
        BUILD_TAG: "${BUILD_TAG}"    # $VAR / ${VAR} are expanded from the host environment
      secrets:                       # -> --secret <spec> (needs BuildKit)
        - id=mytoken,env=MY_TOKEN    # forward a host variable as a build secret
        - id=npmrc,env=NPMRC         # a file: export its content as NPMRC first
      extra_args: ["--target", "runtime"]
      buildkit: true                 # optional: force DOCKER_BUILDKIT on or off
```

- **`args`** become `--build-arg KEY=VALUE`. The expansion reads the host environment **without
  its credentials**. A value such as `"$ANTHROPIC_API_KEY"` does not expand to the key, so a
  task cannot bake a secret into an image layer.
- **`secrets`** become `--secret <spec>`. A spec is exactly `id=NAME,env=VAR` (in either
  order): it forwards the host variable `VAR`. Any other form (a file `src=`, a `type=`, a bare
  `id=`) is refused when the task loads. For a secret file, export its content in a host variable
  and name that variable; do not put it in the build context, which an image layer can keep. Read
  the secret in the Dockerfile with `RUN --mount=type=secret,id=NAME ...`. Only the step that
  mounts it sees it. BuildKit keeps no secret mount in a layer, but a step that writes the value
  to a file puts it in the image. Secrets need BuildKit.
  - The `docker build` client gets each variable `VAR` that a secret names. The container never
    gets it, and the value never goes on a command line. If the host does not set the variable,
    the run logs a warning that names it, and Docker gives the build an empty secret.
  - With `--ssh` in `extra_args`, the client also gets `SSH_AUTH_SOCK`. Every step of the task's
    Dockerfile that mounts the SSH agent can then sign with each key of your agent, and a remote
    `DOCKER_HOST` builder gets the agent too.
  - The client keeps the host's `DOCKER_*` and `BUILDX_*` variables, so `BUILDX_BUILDER`
    selects the builder.
- **`extra_args`** are raw flags that go before the build context (`--target`, `--network`,
  `--platform`).
- **`buildkit`** sets `DOCKER_BUILDKIT`. When you omit it, the build uses the daemon's default.
  Set `true` or `false` to force it for one task.

## Authentication

A container cannot reach the macOS Keychain. The agent's HOME in the container is a copy, not
the host's HOME (see [The agent's HOME](#the-agents-home)).

A name that the task's harness declares in its `credential_variables` reaches its agent through
the launch with no passthrough entry (see the model credential below). The default
`env_passthrough` forwards these host variables when the host sets them; under coder-eval's own
docker driver its model-credential entries matter only for a Harbor export. No value appears on a
command line:

- Claude: `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_BASE_URL` (the gateway that
  `ANTHROPIC_AUTH_TOKEN` is for), `ANTHROPIC_MODEL`.
- Routing: `API_BACKEND`.
- Bedrock: `AWS_BEARER_TOKEN_BEDROCK`, `AWS_REGION`, `BEDROCK_MODEL`, `CLAUDE_CODE_USE_BEDROCK`.
- LiteLLM: `LITELLM_BASE_URL`, `LITELLM_AUTH_TOKEN`, `LITELLM_MODEL`, `LITELLM_SMALL_MODEL`,
  `LITELLM_COST_LOG`.
- Codex: `CODEX_BASE_URL`, `CODEX_MODEL`. `CODEX_API_KEY` is not forwarded: the Codex adapter
  receives it on stdin and puts it in the app-server's environment only.
- Antigravity: `ANTIGRAVITY_MODEL`. `GEMINI_API_KEY` is not forwarded: the Antigravity adapter
  receives it on stdin, and the SDK sends it in its handshake.
- Pi and OpenCode: `OPENROUTER_API_KEY`.
- Grok Build: no entry. `GROK_API_KEY` reaches the grok agent through its launch, because the
  harness declares it, and the host reads `GROK_BASE_URL`. On the Bedrock and the LiteLLM routes
  the launch gives grok `AWS_BEARER_TOKEN_BEDROCK` or `LITELLM_AUTH_TOKEN` from coder-eval's
  settings.
- Freehand: no entry. `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` reaches the freehand agent through
  its launch, because the harness declares both, the key of its provider first, and the host reads
  `FREEHAND_OPENAI_BASE_URL`. On the Bedrock and the LiteLLM routes the launch gives freehand
  `AWS_BEARER_TOKEN_BEDROCK` or `LITELLM_AUTH_TOKEN` from coder-eval's settings.
- UiPath: `UIPATH_LLM_BACKEND`, `UIPATH_ACCESS_TOKEN`, `UIPATH_URL`, `UIPATH_TENANT_ID`,
  `UIPATH_ORGANIZATION_ID`, `UIPATH_CLI_DISABLE_VERSION_SYNC`.

A macOS host with only a Claude subscription login sets `CLAUDE_CODE_OAUTH_TOKEN` (made with
`claude setup-token`). Then docker Claude tasks run without `ANTHROPIC_API_KEY`.

A plain variable (`API_BACKEND`, `AWS_REGION`) is set on the container. A credential-named
variable (`*_KEY`, `*_TOKEN`, `*_SECRET`, `*_PASSWORD`, or a coder-eval credential) is never set
on the container, so `docker inspect` does not show it. It is of one of two classes:

- **A model credential** is a coder-eval credential (`ANTHROPIC_API_KEY`,
  `AWS_BEARER_TOKEN_BEDROCK`, `LITELLM_AUTH_TOKEN`), a name that a harness declares for its
  agent (`CLAUDE_CODE_OAUTH_TOKEN`, `OPENROUTER_API_KEY`, `OPENAI_API_KEY`), or a key that a
  harness reads from its own settings (`CODEX_API_KEY`, `GEMINI_API_KEY`). It reaches only the
  agent of the harness that uses it, through that agent's launch. A Claude task does not get
  `OPENROUTER_API_KEY`, and a Pi task does not get `ANTHROPIC_API_KEY`. A name that a harness
  declares reaches its agent with no passthrough entry, as on a local driver: the first one that
  the host sets wins, in the harness's order, so with both set `ANTHROPIC_AUTH_TOKEN` wins over
  `CLAUDE_CODE_OAUTH_TOKEN`.
  No harness declares `AWS_BEARER_TOKEN_BEDROCK` or `LITELLM_AUTH_TOKEN`, so neither is forwarded
  to a container: for a Bedrock or a LiteLLM route, the Claude, the Grok Build and the Freehand
  launches read the value from coder-eval's settings and give it to their agent only, in its
  launch env.
- **A task secret** is every other forwarded credential-named variable, for example
  `UIPATH_ACCESS_TOKEN` or a `MY_CUSTOM_TOKEN` that you add. Every command in the container gets
  it through a 0600 env-file: the agent, `pre_run`, `post_run` and the grade commands. An
  env-file line cannot carry a newline, so a task secret whose value holds one stops the
  replicate before its container starts, with an error that names the variable.

A task secret is readable by any command that the agent runs in the container. To keep a key
out of one task's container, replace the list without it. An agent judge's container takes no
name from that list: its own model credential comes from the host environment through its
launch. A detached grade (`coder-eval evaluate`) forwards no variable, so it gets no task secret.

`LITELLM_BASE_URL` is the one variable that is forwarded with a value. A loopback address
(`localhost`, `127.0.0.1`) is rewritten to `host.docker.internal`, because a bridge-network
container cannot reach the host's loopback. Under `network: host` the address is kept as
written.

Every container on `network: bridge` gets `--add-host host.docker.internal:host-gateway`,
whatever the passthrough list holds, so the alias resolves on a Linux host too. `network: host`
and `network: none` get no alias. Only Docker Desktop (macOS, Windows) routes `host-gateway` to
the host loopback. On native Linux, rootful docker resolves it to the `docker0` bridge address and
rootless docker to its own network namespace, so a proxy that listens only on `127.0.0.1` is not
reachable. Bind the proxy to the bridge address, or use `network: host`.

**To add variables to the defaults**, use `env_passthrough_extra`:

```yaml
sandbox:
  driver: docker
  docker:
    env_passthrough_extra: ["MY_CUSTOM_TOKEN", "DEBUG_FLAG"]  # keeps every default
```

**To replace the list**, use `env_passthrough`:

```yaml
sandbox:
  driver: docker
  docker:
    env_passthrough: ["MY_CUSTOM_TOKEN", "ANTHROPIC_API_KEY"]
```

An entry that holds `*`, `?` or `[` is a pattern over the host's variable names. For example,
`ANTHROPIC_*` forwards every variable whose name starts with `ANTHROPIC_`. A Harbor export refuses
a pattern, because Harbor's `task.toml` takes exact names: list the names instead.

<a id="home-is-forwarded-by-default"></a>

### `HOME` is not forwarded

`HOME` is never forwarded, even when `env_passthrough` or `env_passthrough_extra` names it.
In the container, `HOME` is `/root`, the image's own HOME. The host's `~/.claude` is not
mounted: for Claude Code, the builder copies only the settings file, and the login file when the
login is the agent's credential, into the container HOME (see [The agent's HOME](#the-agents-home)). A `~` or `$HOME` in an `extra_mounts` destination is
`/root` too.

## The agent's HOME

The agent's HOME is the image's own `/root`, handed over to the agent's uid (uid 1000 by
default); under `user: root` it stays root's. Before the agent starts, the builder copies the
files that the harness lists in its contract into it, when they are files on the host. Claude
Code lists `~/.claude/settings.json`, and its login file `~/.claude/.credentials.json`. The
builder copies the login file only when the login is the agent's credential: a direct route on
which no Anthropic key or token is set. With a key or a token set, or on a Bedrock or LiteLLM
route, the container gets no login file. No other built-in harness lists a file, so only a Claude
container gets the Claude login. The builder
also writes the login-shell profiles. Nothing else of the host `~/.claude`
enters the container: not its `plugins/`, `skills/`, `commands/`, `agents/`, hooks or
`CLAUDE.md`. A macOS host keeps the Claude login in the keychain, so there the container
authenticates through a forwarded key. The files are copies, not a mount: the agent can write
to them, and the host's `~/.claude` does not change. `CODER_EVAL_NO_CLAUDE_MOUNT=1` removes even
these files.

The skills arrive through a read-only mount. The run builds one tree for each distinct set of
staged plugins, once, in a host temp directory (`coder_eval_skills_*`). Every container of the
run whose task stages plugins mounts that directory `:ro` at `/opt/coder-eval/skills`, and the
agent's CLI gets `/opt/coder-eval/skills/<key>`. A task without skills gets no mount. The docker
daemon must see the host temp directory (Docker Desktop shares it by default; Colima or a remote
daemon may not). If the container cannot see the tree, the build fails at the framework
boundary. Only the skill directories of each staged plugin travel, and
each copied skill is checked against the digest that `plan` recorded. Neither the agent nor root
in the container can write the tree. The agent can list the other trees of the same run. The
authored plugin root is never visible in the container. The run removes the directory when it
ends. In a run, a grade command finds the plugin folders in `$PLUGIN_DIRS`; nothing is mounted
under the workspace.

A harness can name one host directory it runs from, its vendor dir. Docker mounts it `:ro` at
`/opt/coder-eval/vendor/<its name>`; Delegate mounts its SDK install's `node_modules` there
(see [Delegate](agents/DELEGATE.md#running-in-docker)). The agent can read it, so it must hold no
secret, and a vendor dir that is `/` or holds the host HOME is refused. The framework dir is
reserved whole, so no task mount shadows it.

## Running the agent as a uid

The agent runs as uid 1000 by default.
`sandbox.docker.user` sets another uid, or `root`:

```yaml
sandbox:
  driver: docker
  docker:
    user: 1000
```

Or pass `--set sandbox.docker.user=<uid>` on the command line. The uid is also the group: docker
gets `--user 1000:1000`, because a bare uid would get gid 0, root's group.

- **What the agent runs as.** Two kinds of command get `--user` and run as the uid: the agent's
  own processes (the harness CLI or SDK, and a harness's per-turn setup: Codex creates its
  `CODEX_HOME` and copies skills), and each grade command (a `run_command` or a vendor
  criterion's command), because it can run code that the agent wrote. The build steps,
  `pre_run`, `post_run` and the grader layer run as the image's user. The sweep is root, so the
  agent cannot stop it.
- **What the agent owns.** The runner hands over the workspace, the whole HOME and the recorder
  log to the uid before the first turn and after each between-turn check in a dialog task. A detached grade
  (`evaluate`, `run --resume`) hands the workspace over before it grades and gives it back after.
  The hand-over first stops every process of the uid, then runs one command as uid 0 on the
  grader layer. The command skips an entry that the uid already owns.
- **The grade's HOME.** A grade command gets `HOME=/root`, which the hand-over gave the uid, in
  the run and in a detached grade.
- **The handed-over image.** A chown of a large image HOME is slow: overlayfs copies up each
  file that it touches. So, once for each image id and uid, the runner commits a local copy of
  the task's image whose HOME the uid already owns, `coder-eval-handed-over:<id>-<uid>`, with the
  label `org.coder-eval.handed-over-from=<image id>`. Every later replicate on that image starts
  from it, and its hand-over chowns only what the framework wrote. The first replicate on a new
  image pays the prepare once (about a minute for the skills image). The record keeps the id of
  the task's own image. If the prepare fails, the runner logs a warning and runs the task's
  image; the hand-over then chowns the whole HOME. A detached grade and an agent
  judge, which pin the task's image, start from the same copy. A restored snapshot gets no
  prepare: its HOME is the agent's already. A
  workspace or HOME that is `/` or holds `/opt/coder-eval` is refused. The
  command changes a symlink itself, never its target, never crosses a mount and skips a file
  with more than one hard link. A file the runner writes into those paths later (a launch's
  config file) is written as the uid.
- **What stays root's.** The recorder shims and the grading material are root-owned. The agent
  can append to the recorder log, but it cannot rewrite a shim. A root `0700` directory is
  unreadable to it, and it cannot replace the image's `/bin/sh`.
- **HOME must be chownable.** An image whose HOME cannot be chowned (a read-only root
  filesystem, a HOME on a read-only volume) fails the replicate at build, as `BUILD_FAILED` with
  the error boundary `sandbox` and a message that names the path and the uid.
- **Disk.** Each handed-over image adds the copied-up HOME as one layer (about 478 MB for the
  skills image). After the next prepare, a handed-over image whose base image is gone is removed.
  The other old handed-over images stay until you prune them:
  `docker image prune -a --filter label=org.coder-eval.handed-over-from`. Do not prune while a
run is going: a snapshot of a handed-over container carries the same label. Without a handed-over
  image, the hand-over copies HOME into the container's writable layer, and that counts against
  `max_disk_mb`.
- **A Linux host.** The hand-over changes the host ownership of the bind-mounted workspace to the
  uid. When the container stops, the runner gives the workspace back to your user, so you can
  still move or delete the run's files. On Docker Desktop (macOS) the chown inside the bind
  mount does not change host ownership.
- **The record.** `execution.environment.user` is the configured user (`"root"` or `"1000"`).

## Migrating a task image that needs root

Most tasks run unchanged as uid 1000: the agent owns its workspace and HOME. A task needs root at
agent time when the agent must:

- install packages with `apt` (or anything else that writes to the system directories) during
  its turn, or `pip install` into a Python environment the image owns (a SkillsBench image's
  `/opt/codex` venv, for example; `pip install --user` works as the uid);
- write outside HOME and the workspace, for example into `/etc`, `/opt` or `/usr/local`;
- bind a port below 1024.

A criterion command runs as the uid too. A command that writes outside the workspace and HOME
(into `/etc`, or a verifier's `/logs/verifier`) needs `user: root`, or an image that prepares that
directory for uid 1000. The SkillsBench Dockerfiles do this:
`RUN mkdir -p /verifier /logs/verifier && chown 1000:1000 /verifier /logs/verifier`.

Such a task opts back in to root in its YAML:

```yaml
sandbox:
  driver: docker
  docker:
    user: root
```

Or, for one run, `--set sandbox.docker.user=root`.

An image with its own `USER` line that is not root is refused at start when the agent is a uid
(the default is uid 1000). The framework runs its own commands as the image's `USER`, so a uid
agent is separated from the framework only when that `USER` is root. Use `user: root`, which sends
no `--user` flag: the agent, the grade's commands and the framework's commands then run as the
image's `USER`. Or use an image whose `USER` is root.

What root costs: the agent can again replace the image's toolchain (`/bin/sh`, `cat`, `python`)
and edit shell profiles, and it can signal the framework's own processes. The grade is still
protected: the grading material is absent while the agent runs, the framework reads through the
read-only grader layer, and, with `sandbox.docker.integrity: true`, the integrity record lists
what changed outside the workspace.

## The workspace and `working_dir`

By default the workspace is a host directory under the [run directory](GLOSSARY.md#run-directory), bind-mounted at `/work`.
The agent's writes land on the host as it works. Under `driver: docker` the default
`--preservation-mode` is `DIRECT_WRITE`, so the workspace is the run's `artifacts/` directory.

Some tasks assume the image's own directory, for example a Dockerfile that copies inputs to
`/app`. Set `sandbox.docker.working_dir` to that path, or to `auto` to read the image's
`WORKDIR`. Then there is no workspace mount. The agent works in the image's directory, and the
runner copies that tree out to the run directory at the end. The copy leaves out credential
stores (`.ssh`, `.aws`, `.docker` and others), the HOME folders and files that any registered
harness's contract names (`.claude`, `.claude.json`, `.codex`, `.gemini`, `.pi` and others) and
build noise. Each name matches at any depth, so a project folder of the same name under
`working_dir` (a project-level `.codex/`, `.gemini/` or `.pi/`) is not copied out either.

`working_dir` cannot be `/`, `/work` or a path under `/opt/coder-eval`. An `extra_mounts`
destination cannot shadow those paths either.

An `extra_mounts` entry is `src:dst[:ro|rw]`. The source is a host path: `~` and `$VAR` expand
against the host. The destination is a container path: `~` and `$HOME` are `/root`, the
container HOME, and a named user's home (`~alice/data`) is refused. Thus `~/.aws:~/.aws:ro`
mounts the host `~/.aws` at `/root/.aws`.

## Run directory safety (`--run-dir`)

Under `driver: docker`, each replicate's workspace is a directory in the run directory,
`<run-dir>/<variant_id>/<task_id>/<NN>/artifacts/`, one directory for each
[variant](GLOSSARY.md#variant). It is bind-mounted **read-write** at
`/work`, so the agent's writes land on the host. The other record files (`execution.json`,
`grades.jsonl`, `run.json`) are written by the host process, not from inside the container.
Under `working_dir` there is no workspace mount: the runner copies the tree out at the end.

- **Do not put a symlink in the `--run-dir` path.** Docker follows a symlink in a bind-mount
  source, so the container can then write to the place that the link points at.
- **Use a directory for runs only.** The default, a timestamped directory in `runs/`, is safe.
- **A later grade checks the path.** `evaluate <run_dir>` and `run --resume` refuse a replicate
  whose `artifacts/` resolves outside the run directory.

## Limitations

- **One container per replicate.** Each replicate starts a fresh container, and no container
  is reused across tasks.
- **`max_disk_mb` is enforced or refused.** Some daemons, Docker Desktop among them, accept
  `--storage-opt size=` and ignore it. The runner reads the root filesystem size when the
  container starts, and it refuses the task when the limit does not hold.
- **A root agent ignores file modes.** Under `user: root` read-only file modes do
  not stop the agent. The copy is what protects the authored material: a write to it changes
  nothing on the host.

## See also

- [Tutorial 06: Use Docker isolation](tutorials/06-use-docker-isolation.md)
- [Task reference: `SandboxConfig`](TASK_REFERENCE.md#sandboxconfig)
- [Record format](RECORD_FORMAT.md): `execution.json`, `trajectory.json` (the
  [trajectory](GLOSSARY.md#trajectory)), `grades.jsonl` and `run.json`
