# 0027. The Windows host

## Context

coder-eval runs on a Windows host with the tempdir driver (ADR 0010#docker-needs-a-posix). Windows
has no signal to a process group, it refuses a move or a write of a file that another process
holds open, and `cmd.exe` reads a command line by its own rules. A module that reads a POSIX-only
name can pass every test on Linux and macOS and fail to import on Windows.

## Decision

- <a id="windows-program-found-on"></a>**On Windows a program is found on the child's PATH, and a
  batch file takes only safe arguments.** `host.spawn` resolves argv[0] with `shutil.which` on the
  spawn's own PATH (PATHEXT applies), because `CreateProcess` searches the parent's PATH and adds
  only `.exe`. A `.bat` or `.cmd` runs only when no argument holds `&|<>^%!"` or a line break:
  `cmd.exe` parses a batch file's arguments again, so such an argument could run a command
  (BatBadBut). `src/coder_eval_adapter/spawn.py::windows_argv` holds both rules.
- <a id="string-command-host-shell"></a>**A string command runs in the host's shell: `sh` on POSIX,
  `cmd.exe` on Windows.** A command in the corpus is written so that both shells run it. A Python
  one-liner is `python -c "…"`, with single quotes inside.
- <a id="windows-interrupt-kills-tree"></a>**On Windows the interrupt and the kill are one tree
  kill.** Windows has no group signal, and `terminate()` of the leader leaves its children; so both
  are `taskkill /T /F` of the live tree, and a harness gets no flush there. A leader that already
  exited is left alone, because its pid can name a stranger.
- <a id="windows-job-holds-every"></a>**On Windows a local environment holds every process that it
  starts in one Job Object, and its give-back and `stop()` end the job.** `uip rpa` leaves its
  headless Studio (`UiPath.Studio.Helm.exe`) running after its command exits. Helm holds the
  workspace, so the workspace cannot be moved or removed, and `taskkill /T` does not reach Helm,
  because its parent has exited. The job does not allow breakaway, so a descendant of a member is a
  member too. Accepted: a child that starts before its parent's assignment escapes the job, and
  `preserve` then copies the workspace. The give-back skips the end while a process is spared.
- <a id="windows-preserve-copies-when"></a>**On Windows `preserve` retries the move while ended
  processes release their files, then copies what it cannot move, and keeps what it cannot copy.**
  Measured: the rename still fails for up to 4 s after the job ends, so `preserve` tries it for
  about 5 s (`env/host.py::RELEASE_TRIES`). The copy uses extended-length (`\\?\`) paths, because
  the destination can pass 260 characters and a host may not enable long paths. A copy that misses a
  file, or that cannot start, leaves the source whole, so no file is lost.
- <a id="windows-write-retries-sharing"></a>**On Windows an atomic write or append retries a sharing
  violation.** The open of a file for an append, the open of a replicate log and the `os.replace`
  that publishes an atomic write are tried again on `PermissionError`, because a scanner can hold a
  new file open for a short time (arch#values-records). No other operation of the store is tried
  again, and on POSIX that error raises at once.
- <a id="shipped-modules-import-everywhere"></a>**Every shipped module imports on Windows.** No
  module reads `signal.SIGKILL`, `os.killpg`, `os.getuid` or another POSIX-only name at import; a
  read goes inside a function, behind a branch on `env.host.POSIX` or a check that the name exists.
  `tests/test_shipped_imports.py` imports every module of the shipped packages, and the `windows`
  job runs it.
- <a id="windows-job-runs-passing"></a>**The `windows` job runs `make test-windows`: the `make test`
  suite, `coder-eval --help` and the agentless smoke.** So Windows runs the suite that Linux and
  macOS run. A Windows failure is fixed, or the test skips with a reason that names the POSIX
  capability it needs. The job runs on `uipath-windows-latest` (`windows-latest` for a fork); its
  timeout is in arch#values-tests.
- <a id="windows-smoke-runs-hello"></a>**`windows-smoke` runs `hello_date` with Claude through
  Bedrock on Windows, and never for a fork.** It is a separate job, because a job that reads a
  secret carries the fork guard in its own `if` (`tests/test_workflows.py`), and the `windows` job
  must still run for a fork. The CLI is the SDK wheel's `claude.exe`, so `uv.lock` pins it, and
  `tests/unit/env/test_dockerfiles.py` holds the framework image's CLI at the same version.
- <a id="test-spawn-fresh-environment"></a>**A test spawn's fresh environment keeps `SYSTEMROOT`,
  and R19 holds it.** A Windows child without `SYSTEMROOT` does not start, and the defect shows only
  on the Windows job.

## Alternatives rejected

- **`taskkill /T` of each spawned process before the preserve.** It reaches only a live leader's
  tree, and Helm's parent has exited.
- **A longer wait before the move, without a kill.** Measured: the rename still failed after 10 s.
- **`uip rpa project close` from the framework.** It is a vendor command in the environment layer,
  and it releases one project, not every holder.
- **Killing each process that holds a workspace file.** It can kill a process that this run did not
  start.
- **A job that allows breakaway.** Node puts its own children in a nested job that lets their
  children leave silently, so Helm could leave ours.

## Consequences

- A new spawn path of the local driver adds its process to the job, as `_start` does.
