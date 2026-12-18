# 0010. The environments: local, tempdir and docker

## Context

An `Environment` is where one replicate's processes run and its files live
(arch#environment-protocol). `LocalEnvironment` (`driver: tempdir`) is a directory and subprocesses
on the host; `DockerEnvironment` (`driver: docker`) is one container per replicate. They differ in
what they isolate, which user the agent runs as, and what outlives a killed host.

## Decision

- <a id="tempdir-replicate-gets-fresh"></a>**A tempdir replicate gets a fresh workspace on the host
  HOME.** `LocalEnvironment` declares `isolation: none`: the agent runs as the user, and the record
  says so. Accepted: the agent can change the user's settings, memory and sessions, and a harness
  also reads the user's own configuration: Codex finds the skills in `~/.agents/skills` beside the
  staged ones. Parallel replicates share that state; docker is the driver for comparable runs.
- <a id="four-network-build-commands"></a>**Four network build commands retry, and no other; a
  missing tool is not retried.** The exit code decides, never stderr; exit 127 or a failed spawn
  goes to the fallback, or to `BuildError`, at once. A retry takes no agent time.
- <a id="keepalive-is-bounded"></a>**A replicate container's keepalive is bounded.** Its entrypoint
  is `sleep <bound>` under `--init` and `--rm`, so a container whose host died stops by itself. The
  margin over `task_timeout` holds the build, `pre_run`, `post_run` with their retries, the grade
  and the give-back; a new retry site is checked against it.
- <a id="container-starts-are-bounded"></a>**Container starts are bounded in each process, and a
  start has a timeout of its own.** A daemon that starts many containers at once answers slowly,
  and a start that times out fails the replicate as `infra_error`. So in one process at most
  `docker_proc.MAX_CONCURRENT_STARTS` starts run at once: the grader volume's probe, and a
  replicate's container from `docker run -d` to ready. The probe, `docker run -d` and the removal
  of a failed start wait `docker_proc.DOCKER_START_TIMEOUT_SECONDS`, not the shorter timeout of the
  other client calls.
  The bound is per process: two runs on one daemon do not share it.
- <a id="docker-needs-a-posix"></a>**The docker driver needs a POSIX host, and `plan` refuses it on
  Windows.** The driver bind-mounts host paths, gives a uid run's workspace back by uid and gid, and
  signals process groups; a Windows host has drive-letter paths, no uid and no process groups.
  `plan` refuses `sandbox.driver: docker` when `env.host.POSIX` is false, so a task fails at plan
  with the field named, not at execute. `evaluate` compiles a task file the same way, so it
  refuses a docker task file on such a host even where the grade runs on the host; a detached
  grade of a stored docker row with no task file runs there only with `--allow-host-grading`.
  `export` compiles a docker task on any host, because it writes files for another host and runs
  nothing here.
- <a id="run-sweeps-dead-owner"></a>**A run sweeps a dead owner's containers once, at its start.**
  Each container names its owner host and pid in two labels. `run` and `execute` remove this host's
  containers whose owner pid is dead. A daemon that does not answer removes nothing.
- <a id="signal-names-process-never"></a>**A signal names a process, never the container.** With no
  in-container pid, `DockerEnvironment.interrupt` and `kill` raise `EnvError`, because
  `docker kill --signal` signals pid 1 and destroys the workspace.
- <a id="interrupt-and-kill-only"></a>**The protocol interrupts or kills a process group; it never
  names a signal.** `Environment.interrupt` and `Environment.kill` are the only process controls, so
  no caller names `signal.SIGKILL`, which Windows lacks, and each driver maps them: POSIX sends
  SIGINT and SIGKILL to the group, Windows runs `taskkill /T /F`, and docker sends `kill -INT` or
  `kill -KILL` to the in-container group.
- <a id="windows-program-found-on"></a>**On Windows a program is found on the child's PATH, and a
  batch file takes only safe arguments.** `host.spawn` resolves argv[0] with `shutil.which` on the
  spawn's own PATH (PATHEXT applies), because `CreateProcess` searches the parent's PATH and adds
  only `.exe`. A `.bat` or `.cmd` runs only when no argument holds `&|<>^%!"` or a line break:
  `cmd.exe` parses a batch file's arguments again, so such an argument could run a command
  (BatBadBut). A program counts as a batch file by its name with trailing dots and spaces removed,
  also when it is not found, because `CreateProcess` then searches places of its own. An npm shim
  with a prompt that holds one is refused at spawn, and the error says to install the program's
  native `.exe`. POSIX spawns are unchanged. Known gap: on Windows `shutil.which` looks in the calling
  process's working directory first; tempdir isolation is best effort, so this is not closed.
- <a id="windows-child-gets-systemroot"></a>**On Windows a child gets `SYSTEMROOT`.** Without it,
  Windows cannot load the child's system modules: asyncio's `_overlapped`, winsock and `taskkill`
  fail. When the child's environment has no `SYSTEMROOT` (in any letter case), the spawn seam
  (`host.spawn` and the Claude adapter's CLI spawn) copies it from this process. It is an OS
  location, not a credential. A POSIX child gets its environment unchanged.
- <a id="windows-mock-dirs-no-bit"></a>**On a local environment on Windows a `mock_path_dirs` entry
  is put on the PATH, and nothing is made executable.** NTFS has no execute bit, and the POSIX loop
  that sets it does not run in `cmd.exe`. The condition is on the local environment: a POSIX host
  and a container still get the loop.
- <a id="clone-keeps-bytes"></a>**A `repo` source is cloned with `core.autocrlf=false` in the new
  repository.** So the checkout holds the bytes of its commit, as a template copy does, also on a
  host whose own git configuration sets `core.autocrlf=true`. A gitattributes rule that asks for
  `eol=crlf`, in the repository or in the host's git configuration, still applies.
- <a id="local-step-reads-host"></a>**On an environment with `isolation: none`, a build step that
  only reads the host's files reads them in this process.** So it does not depend on the host's
  shell, which is `cmd.exe` on Windows. The uipath plugin-tools step and its manifest probe answer
  in this process: they find `uip` with `shutil.which` on the child's PATH (the prepend first;
  PATHEXT is this process's, as for ADR 0010#windows-program-found-on), read the manifests as
  JSON, and, on every host, take a `node_modules/@uipath` beside the found `uip` when no ancestor
  of its real path is one (npm's Windows layout puts `uip.cmd` there). A
  relative path starts at the workspace, where the child runs, and a path that cannot be stat'ed
  is false, as for the shell's `test`. In a container, the step asks the container's shell. When the
  step finds no plugin-tools folder, it still asks `uip --version` in the environment, on the
  environment's own PATH, so a standalone `uip` is measured. That probe does not search the build's
  prepend, where a `record_cli` shim may sit. When the `uip` that the build finds is on the
  prepend, the agent runs only that one, so the step records no version.
- <a id="string-command-host-shell"></a>**A string command runs in the host's shell: `sh` on POSIX,
  `cmd.exe` on Windows.** A command in the corpus is written so that both shells run it. A Python
  one-liner is `python -c "…"`, with single quotes inside.
- <a id="docker-agent-runs-uid"></a>**The docker agent runs as uid 1000; `user: root` opts out.**
  `sandbox.docker.user` is `"root"` or a `StrictInt` above 0, because lax coercion would turn `true`
  into uid 1. A uid cannot read a root `0700` dir, signal a root process or replace `/bin/sh`.
- <a id="agent-code-gets-user"></a>**The agent's exec and the grade's commands get `--user`.** Under
  a uid, `as_agent=True` adds `--user uid:uid`, because a bare uid gets gid 0. A grade command
  (`Workspace.run`) can run code that the agent wrote, so it runs as the agent
  (ADR 0012#grade-commands-run-as-agent). Every other framework command runs as the image's `USER`,
  except the hand-over, the give-back and the scratch writes, which run as uid 0. Under a uid,
  `start()` refuses any `USER` but root or `root:<group>`, so the sweep can signal the agent; a
  failed inspect fails closed.
- <a id="hand-over-gives-agent"></a>**The hand-over gives a uid agent its own files, and `stop()`
  gives the workspace back, under a uid and under `user: root`.** The hand-over runs after the
  build, after each between-turn grade, before a detached grade and
  before an agent judge's turn in its own container (ADR 0013#agent-judge-runs-in-container).
  It kills the uid's processes and chowns the workspace and HOME as uid 0, skipping `extra_mounts`
  and refusing `/` and a root that holds `/opt/coder-eval`. `HandOverError` ends the replicate
  `BUILD_FAILED` at build and `CRASHED` between turns.
- <a id="preserve-gives-workspace-back"></a>**`preserve` gives the workspace back to the host user
  before it moves it, under every docker user.** `finalize` keeps a bind-mounted workspace before
  `stop()`. On a Linux daemon each file then still has the agent's uid, or the image user's under
  `user: root`, and the host user can neither `chmod` it nor move its root to another directory.
  So `Environment.give_back` kills the agent's processes and chowns the workspace to the host user
  as uid 0, the same give-back that `stop()` runs, and `preserve` calls it after the prune and before
  the move.
- <a id="windows-job-holds-every"></a>**On Windows a local environment holds every process that it
  starts in one Job Object, and its give-back and `stop()` end the job.** `uip rpa` leaves its
  headless Studio (`UiPath.Studio.Helm.exe`) running after the command that started it exits. Helm
  keeps its working directory and the project's compiled assemblies in the workspace, so the
  workspace cannot be moved or removed, and `taskkill /T` does not reach it, because its parent has
  exited. Each spawn is assigned to the job when the spawn returns, and the job does not allow
  breakaway, so Helm, a descendant of the agent's `uip` call, is in it (spike: in three Windows
  tasks the only holder was Helm, always in the job, and every task succeeded). A child that starts
  before its parent's assignment escapes the job. A venv's `python.exe` launcher, which starts the
  session adapter, and `cmd.exe /c`, which runs a shell command, each start their child at once, so
  on a lost race the agent's whole tree, Helm included, is outside the job, and `preserve` then
  copies the workspace (accepted: tempdir isolation is best effort). The end also stops a per-user
  build server that this environment's build started, such as an MSBuild node, even while another
  replicate's build uses it. The give-back skips the end while a process is spared. A failed
  assignment is logged at DEBUG.
- <a id="windows-preserve-copies-when"></a>**On Windows `preserve` retries the move while ended
  processes release their files, then copies what it cannot move, and keeps what it cannot copy.**
  Right after the job ends the job is empty, but the rename still fails for a few seconds while the
  handles close (spike: under 4 s), so `preserve` tries it again for about 5 s. Then it copies the
  tree through extended-length (`\\?\`) paths, because the destination under the run directory can
  pass 260 characters and a host may not enable long paths (spike: `LongPathsEnabled` is 0 on the
  ADO agent). The link drop and the read grant walk the same extended-length root. A copy that
  misses a file, or that cannot start, says so in a WARNING and leaves the source whole, so no file
  is lost; a complete copy removes the source, and a WARNING names what stays. On POSIX `preserve`
  keeps `shutil.move`.
- <a id="kept-workspace-no-escaping-link"></a>**The kept workspace holds no symlink that resolves
  outside it, except inside a dependency tree.** After the in-run grade and the move, `preserve`
  drops on the host each link whose resolved path is outside `artifacts/`: an absolute target, a
  `..` climb and a chain through another link alike. The in-run grade still follows such a link.
  A link inside a dependency tree stays
  (`.venv/bin/python` is an absolute link by design). The drop runs also when no grade has
  seen the workspace (`keep=None`), so a later detached grade cannot follow such a link outside a
  dependency tree; with `keep=None` no tree is pruned, so a link inside one stays (a backlog row).
  On docker, an absolute link to the container's own workspace path (`/work/...`) also resolves
  outside `artifacts/` on the host and is dropped; a relative link is kept. `finalize` stops a
  `working_dir` container before it preserves, so the same drop covers that capture. One WARNING
  counts the dropped links. The read grant runs after the drop, so a directory the drop opened is
  readable too.
- <a id="extra-mounts-source-expands"></a>**An `extra_mounts` source expands on the host; its
  destination in the container.** In the destination `~` and `$HOME` are `/root`, and the
  destination meets the reserved-path check.
- <a id="uid-runs-handed-over-image"></a>**A uid runs a handed-over image, cached for each (base
  image id, uid), unless its image is a restored commit.** A chown of a full image HOME copies up
  every entry in each fresh container. A pinned base image (an agent judge's, a detached grade's)
  gets the same cache; a restored commit holds the agent's HOME already and `stop()` removes it. A
  prepare is an optimisation, never a gate: on failure the hand-over chowns the whole HOME. The
  record keeps the base image id, so a detached grade's digest check holds; the image holds no
  credential, because the prepare runs before any upload. After a new prepare, the driver removes
  each handed-over image whose base id the daemon no longer holds and that this process did not
  hand out; `docker rmi` without `-f` keeps an image that a container uses. A second process that
  resolved that base before it went is not protected: its replicate fails at start, and a delete
  of that replicate's `execution.json` runs it again.
- <a id="task-image-has-no-attestation"></a>**A task's Dockerfile image is built with no default
  attestation, so equal build inputs give one image id.** BuildKit's default provenance
  attestation holds the build time, so each build of the same inputs gets a new id, and each
  replicate prepares a new handed-over image. `_build_env` sets `BUILDX_NO_DEFAULT_ATTESTATIONS=1`
  for the build client; the legacy builder ignores it, and a task's own `--provenance` or
  `--attest` in `build.extra_args` still applies.
- <a id="scratch-is-root-owned"></a>**Scratch and the framework's material are root's under every
  image `USER`.** `docker cp` keeps the host uid, which the agent may share. A file into the agent's
  own paths goes through a root-owned copy in scratch, so a link the agent planted redirects
  nothing.
- <a id="one-read-only-skill-tree"></a>**A run has one read-only skill tree for each distinct
  `StagedPlugins`.** A container whose task stages skills mounts it `:ro` from `docker run`; a task
  without skills gets no mount, so a control arm cannot read a treatment arm's skills.
- <a id="buildkit-secret-spec-id"></a>**A BuildKit secret spec is `id=<id>,env=<NAME>`, and a build
  gets only what it names.** One parser reads the spec, with no fallback to another variable or a
  file. A secret file travels as a host variable, not through the build context, which an image
  layer can keep.
- <a id="framework-image-pins-uv"></a>**The framework image pins its uv and its task Python, and no
  vendor venv shadows it.** `uv` comes from an exact image stage, never `curl | sh` or a floating
  tag; a run never downloads an interpreter. The image adds `ripgrep`, so the two drivers score
  alike.
- <a id="framework-image-runs-run"></a>**The framework image runs `RUN` under bash.** It sets
  `SHELL ["/bin/bash", "-c"]`, and a task image built `FROM` it inherits that, so a task Dockerfile
  whose `RUN` uses `set -o pipefail` builds on the bookworm base, whose dash refuses it. The
  main differences to dash are `echo "a\nb"` (dash expands the `\n`, bash does not) and `echo -e`
  (bash reads it as a flag). They are accepted,
  because without bash a `pipefail` Dockerfile does not build at all. A task
  Dockerfile that sets its own `SHELL` overrides it.
- <a id="image-declares-its-baked"></a>**An image declares its baked-in versions in one file, read
  before the build.** An image may write a flat JSON object of name to version at
  `/etc/coder-eval/image-versions.json` (`IMAGE_VERSIONS_PATH`). Under container isolation,
  `ImageVersionsStep` reads it first, before any template, `pre_run` or turn, so nothing that runs
  in the environment can change it before the record; it lands in `Versions.image_versions`. A
  missing or unreadable file, or the empty object, records `None`; a directory or a file that is not such an
  object records `None` with a warning.
  Under `tempdir` the step reads nothing, so no host file is recorded.
- <a id="one-spared-process-named"></a>**One spared process, named by identity.**
  `Environment.spare(proc)` names the one process that every sweep and the hand-over's kill leave
  alive while it is still that process. Under docker the identity is the in-container pid and its
  start ticks, so a recycled pid is killed.
- <a id="adapter-files-read-only"></a>**The adapter files are two read-only mounts.** Under docker
  `coder_eval_adapter` and one plugin's `adapter.py` are mounted `:ro` under
  `/opt/coder-eval/adapter` from `docker run`, never baked into the image or uploaded. The framework
  dir is reserved whole, so no task mount shadows them.
- <a id="vendor-dir-read-only"></a>**A harness's vendor directory is one read-only mount.**
  `Harness.vendor_dir(environ)` names one host directory that the harness runs from. Under docker it
  is mounted `:ro` at `/opt/coder-eval/vendor/<its name>` from `docker run`; a vendor dir that is `/`
  or holds the host HOME is refused, because the agent can read the mount. The local driver ignores
  it, because the host path is already there. The framework dir is reserved whole, so no task mount
  shadows it.

## Alternatives rejected

- **An image-versions path named by an `ENV` variable.** The skills image must write a new flat
  file either way, and a fixed path needs no lookup.
- **A vendor step that reads `$FLOW_SDK_SETUP_STATUS` into `tool_plugins`.** It reads one vendor's
  nested file, and another image's versions would need another step.
- **A trixie base for the framework image.** Its dash accepts `pipefail`, but the move changes the
  vendor venvs' system Python 3.11 and every apt pin.
- **A message classifier for the build retries.** It reads a tool's text; the exit code decides.
- **A retry of a timed-out `docker run -d`.** The first call can still create the container, so the
  retry must find and remove it by name first. A bound on the starts keeps the daemon from being
  slow in the first place.
- **A heartbeat or a watchdog for orphaned containers.** It is new owner state, and the labels
  already name the owner.
- **A `chmod a+rX` as the agent before `preserve` moves the workspace.** It makes the files
  readable, but on Linux the host user still cannot move a root that it does not own, and a root
  run's files stay ones the host cannot remove.
- **A per-container skill copy, or hard links.** A copy is slower and stays writable; a hard link
  lets the agent write the host file.
- **A spare by pid alone.** It spares the process that takes the pid later.
- **A link filter in the `working_dir` capture.** `preserve` already runs on the captured tree, so
  it would be a second rule for the same files, and it would miss the bind-mounted and tempdir trees.
- **A lexical rule on the link text.** A chain through a link inside a kept dependency tree, and a
  Windows root-relative target, escape it; the resolved path does not.
- **`--provenance=false` in the build argv.** The legacy builder refuses the flag, so the argv
  needs a BuildKit check.
- **A handed-over tag keyed by the image name, not its id.** A rebuilt base then runs a stale HOME.
- **Remove every handed-over image that no container uses.** A replicate between its prepare and
  its `docker run` loses its image.
- **Docker Desktop on a Windows host.** Drive-letter bind mounts, the give-back without a uid and
  the group kill would each need a Windows branch, and no CI job runs docker on Windows.
- **`taskkill /T` of each spawned process before the preserve.** It reaches only a live leader's
  tree, and Helm's parent has exited.
- **A longer wait before the move, without a kill.** The rename still failed after 10 s (spike).
- **`uip rpa project close` from the framework.** It is a vendor command in the environment layer,
  and it releases one project, not every holder.
- **Killing each process that holds a workspace file.** It can kill a process that this run did
  not start.
- **A job that allows breakaway.** Node puts its own children in a nested job that lets their
  children leave silently, so Helm could leave ours.

## Consequences

- A docker exec path keeps `as_agent` off for framework commands and on for each agent spawn path
  and each grade command.
- A new kill path of a driver passes the spare, as `sweep()` and `_kill_the_agent` do.
- A new framework write under scratch goes through `_file_grader`.
- A new spawn path of the local driver adds its process to the job, as `_start` does.
