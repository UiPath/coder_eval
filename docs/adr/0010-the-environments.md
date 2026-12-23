# 0010. The environments: local, tempdir and docker

## Context

An `Environment` is where one replicate's processes run and its files live
(arch#environment-protocol). `LocalEnvironment` (`driver: tempdir`) is a directory and subprocesses
on the host; `DockerEnvironment` (`driver: docker`) is one container per replicate. They differ in
what they isolate, which user the agent runs as, and what outlives a killed host.

## Decision

- <a id="tempdir-replicate-gets-fresh"></a>**A tempdir replicate gets a fresh workspace on the host
  HOME.** `LocalEnvironment` declares `isolation: none`: the agent runs as the user, and the record
  says so. Accepted: the agent can change the user's settings, memory and sessions, a harness also
  reads the user's own configuration, and parallel replicates share that state; docker is the driver
  for comparable runs.
- <a id="four-network-build-commands"></a>**Four network build commands retry, and no other; a
  missing tool is not retried.** The exit code decides, never stderr; exit 127 or a failed spawn
  goes to the fallback, or to `BuildError`, at once. A retry takes no agent time.
- <a id="keepalive-is-bounded"></a>**A replicate container's keepalive is bounded.** Its entrypoint
  is `sleep <bound>` under `--init` and `--rm`, so a container whose host died stops by itself. The
  margin over `task_timeout` (`docker_args.KEEPALIVE_MARGIN_SECONDS`) holds the build, `pre_run`,
  `post_run` with their retries, the grade and the give-back; a new retry site is checked against
  it. It is a bound for a slow daemon, not a sum of the worst cases.
- <a id="container-starts-are-bounded"></a>**Container starts are bounded in each process, and a
  start has a timeout of its own.** A daemon that starts many containers at once answers slowly. So
  in one process at most `docker_proc.MAX_CONCURRENT_STARTS` starts run at once (the grader volume's
  probe, and a replicate's container until it is ready), and each waits
  `docker_proc.DOCKER_START_TIMEOUT_SECONDS`, not the shorter timeout of the other client calls. A
  replicate's `docker run -d` whose client did not finish (or did not start) runs once more under a
  new container name (`kernel/retry.py::TIMED_OUT_RETRY`), and a second timeout fails the replicate
  as `infra_error`. A start that the daemon refused is not run again.
- <a id="late-grader-start-does-nothing"></a>**A grader command that starts after its client gave up
  does nothing, and the sweep, the agent kill and a removal run once more after a failure.** A
  client timeout stops the host client only: the daemon can still start the exec later, and a late
  sweeper can kill the next grader command. So a deadline guard (`docker_args.late_start_guard`)
  comes before each grader script and in the wrapper of each `exec_stream` command: a late start
  exits 124 and runs nothing. The guard bounds when a command starts, not how long it runs. No other
  grader command runs twice (`docker_proc.repeatable`).
- <a id="exec-pid-from-wrapper-line"></a>**The in-container pid of a docker exec comes from the
  wrapper's pid line only.** The wrapper writes `CODER_EVAL_PID <pid> <start ticks>` on stderr
  before its `exec`, and `docker_proc.handshake` waits up to
  `docker_proc.DOCKER_START_TIMEOUT_SECONDS` for it. A client that ends without the line is an exit
  with no pid; one that still runs without it is killed, and the handshake raises `EnvError`.
- <a id="docker-needs-a-posix"></a>**The docker driver needs a POSIX host, and `plan` refuses it on
  Windows.** The driver bind-mounts host paths, gives a uid run's workspace back by uid and gid, and
  signals process groups; a Windows host has drive-letter paths, no uid and no process groups.
  `resolve/checks.py::validate_driver_host` refuses it, so a task fails at plan with the field
  named, not at execute. `export` compiles a docker task on any host, because it runs nothing here.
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
- <a id="local-step-reads-host"></a>**On an environment with `isolation: none`, a build step that
  only reads the host's files reads them in this process.** So it does not depend on the host's
  shell, which is `cmd.exe` on Windows. In a container, the step asks the container's shell.
- <a id="docker-agent-runs-uid"></a>**The docker agent runs as uid 1000; `user: root` opts out.**
  `sandbox.docker.user` is `"root"` or a `StrictInt` above 0, because lax coercion would turn `true`
  into uid 1. A uid cannot read a root `0700` dir, signal a root process or replace `/bin/sh`.
- <a id="agent-code-gets-user"></a>**The agent's exec and the grade's commands get `--user`.** Under
  a uid, `as_agent=True` adds `--user uid:uid`, because a bare uid gets gid 0. A grade command runs
  as the agent too (ADR 0012#grade-commands-run-as-agent). Every other framework command runs as the
  image's `USER`, except the hand-over, the give-back and the scratch writes, which run as uid 0.
  Under a uid, `start()` refuses any `USER` but root or `root:<group>`, so the sweep can signal the
  agent; a failed inspect fails closed.
- <a id="hand-over-gives-agent"></a>**The hand-over gives a uid agent its own files, and `stop()`
  gives the workspace back, under a uid and under `user: root`.** The hand-over
  (`docker_proc.hand_over`) makes the workspace and HOME the uid's. It runs after the build, after
  each between-turn grade, before a detached grade and before an agent judge's turn in its own
  container (ADR 0031#agent-judge-runs-in-container). `HandOverError` ends the replicate
  `BUILD_FAILED` at build and `CRASHED` between turns.
- <a id="preserve-gives-workspace-back"></a>**`preserve` gives the workspace back to the host user
  before it moves it, under every docker user.** On a Linux daemon each file of the bind mount has
  the uid of the agent or of the image user, and the host user can neither `chmod` it nor move its
  root. So `preserve` calls `Environment.give_back`, the give-back that `stop()` also runs, after
  the prune and before the move.
- <a id="kept-workspace-no-escaping-link"></a>**The kept workspace holds no symlink that resolves
  outside it, except inside a dependency tree.** After the in-run grade and the move, `preserve`
  drops each link whose resolved path is outside `artifacts/`: an absolute target, a `..` climb and
  a chain through another link alike. A link inside a dependency tree stays (`.venv/bin/python` is
  an absolute link by design). The drop runs also when no grade has seen the workspace, so a later
  detached grade cannot follow such a link outside a dependency tree.
- <a id="extra-mounts-source-expands"></a>**An `extra_mounts` source expands on the host; its
  destination in the container.** In the destination `~` and `$HOME` are `/root`, and the
  destination meets the reserved-path check.
- <a id="scratch-is-root-owned"></a>**Scratch and the framework's material are root's under every
  image `USER`.** `docker cp` keeps the host uid, which the agent may share. A file into the agent's
  own paths goes through a root-owned copy in scratch, so a link the agent planted redirects
  nothing.
- <a id="one-spared-process-named"></a>**One spared process, named by identity.**
  `Environment.spare(proc)` names the one process that every sweep and the hand-over's kill leave
  alive while it is still that process. Under docker the identity is the in-container pid and its
  start ticks, so a recycled pid is killed.

## Alternatives rejected

- **A message classifier for the build retries.** It reads a tool's text; the exit code decides.
- **A second `docker run -d` under the same name after a timeout.** The daemon can still create the
  first container later, so the second run can meet a name conflict, even after a removal by name.
- **A heartbeat or a watchdog for orphaned containers.** It is new owner state, and the labels
  already name the owner.
- **A `chmod a+rX` as the agent before `preserve` moves the workspace.** On Linux the host user
  still cannot move a root that it does not own, or remove a root run's files.
- **A spare by pid alone.** It spares the process that takes the pid later.
- **A `pgrep -f` fallback when the pid line is late.** It also matches the grader's own `sh -c`, so
  it gives a pid with no start ticks, or a wrong one.
- **A link filter in the `working_dir` capture.** It would miss the bind-mounted and tempdir trees,
  and `preserve` already runs on the captured tree.
- **A lexical rule on the link text.** A chain through a link inside a kept dependency tree, and a
  Windows root-relative target, escape it; the resolved path does not.
- **Docker Desktop on a Windows host.** Drive-letter mounts, the give-back and the group kill would
  each need a Windows branch, and no CI job runs docker on Windows.

## Consequences

- A docker exec path keeps `as_agent` off for framework commands and on for each agent spawn path
  and each grade command.
- A new kill path of a driver passes the spare, as `sweep()` and `_kill_the_agent` do.
- A new framework write under scratch goes through `_file_grader`.
