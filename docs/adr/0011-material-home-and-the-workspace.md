# 0011. Material, HOME and the workspace lifecycle

## Context

Some staged material must reach a step without reaching the agent: the grading material reaches
the grade only after the agent's process tree is gone (arch#rule-grading-material-never). Docker
cannot change the mounts of a running container. The preserved workspace must stay small without
hiding a dependency tree from a later grade. See arch#workspace-builder-workspace-protocol.

## Decision

- <a id="under-docker-no-host"></a>**Under docker, material moves by copy, and no host HOME or
  authored plugin root is inside the environment.** The framework's read-only mounts are made by
  `docker run` only, and no step changes a mount after the container starts. So the agent cannot
  read the authored plugin root, and it cannot write back to the host HOME.
- <a id="task-directory-never-staged"></a>**The task directory never enters an environment.** The
  grade gets only the declared `reference:`, as the copy that `$REFERENCE_DIR` names, and `pre_run`
  and `post_run` get no copy of the task. A file that a grade command reads goes in the reference.
  `plan` refuses a command or a path field that reads `$TASK_DIR`, because the shell would expand
  it to an empty string.
- <a id="post-run-belongs-execute"></a>**`post_run` runs once, also when no grade runs.** ADR
  0012#post-run-runs-after holds its order after a grade. In `execute` it runs at the end of the
  execute phase, and a later detached grade sees what it left. `evaluate <task> <dir> --copy` grades
  the copy, then runs it there. It runs also when the in-run grade records nothing, because a
  cleanup or a released lock must not wait. A failed `post_run` is logged and never fails the row. A
  cancel skips it.
- <a id="login-files-ones-harness"></a>**The login files are the ones the harness lists in its
  contract.** `HarnessContract.home_files` and `login_files` list HOME-relative paths, and the login
  files travel only when the agent's credential is the login (`harness/launch.py::home_copies`).
  `CODER_EVAL_NO_CLAUDE_MOUNT` empties both. Under an isolated driver, `HomeStep` merges them into
  the image's own HOME and never overrides `HOME`. Only a Claude container gets the Claude settings
  and login, and nothing else of `~/.claude` enters any container.
- <a id="capture-drops-harness-home"></a>**A `working_dir` capture drops the private HOME folders
  and files of every registered harness, which their contracts name.** The core list
  (`env/ignore.py`) holds no harness's HOME folder. The capture drops the names of every registered harness
  (`harness/registry.py::harness_home_names`), not only of the one that ran, so a third-party
  harness is covered and an image that bakes another harness's login does not leak it.
- <a id="under-isolated-driver-skills"></a>**Under an isolated driver, a copied skill must equal its
  digest at `plan`.** The copy is digested, not the source, so the check covers both an author's
  change and a copy that did not deliver; a mismatch fails the build at the TASK boundary. The copy
  keeps a link as a link, so a skill must be self-contained.
- <a id="recorder-shim-carries-own"></a>**The recorder shim carries its own matcher and lives
  outside the workspace.** It splices in `inspect.getsource(argv_match)` and imports only the
  standard library, so a module that the agent puts beside it shadows nothing. The shims and the
  live log are under `<scratch>/recorder/`, so a checker's walk never lists a shim.
- <a id="final-grade-writes-recorder-log"></a>**The final grade writes the recorder log into the
  workspace at `cli_mocks/calls.jsonl`.** The log is made again from the stream's `src: recorder`
  lines, which `cli_called` also reads, so a criterion command written for the 0.12.x log reads the
  same records. Only a final grade writes it, never a between-turns check. It first removes
  `cli_mocks/`, so a log that the agent wrote never reaches a checker, and a failed write leaves no
  log, so a checker does not grade a partial one. With no stream it leaves `cli_mocks/` as it is, so
  an adopted directory or a migrated run keeps its own log. The log is the agent's own output, not
  `GradeMaterial`.
- <a id="commands-run-on-environment-path"></a>**`pre_run` and `post_run` run on the environment's
  own PATH.** The framework puts the `mock_path_dirs` entries and the `record_cli` shims on the PATH
  of the agent and of each criterion command, not on the PATH that it gives a `pre_run` or
  `post_run` command. A seed that calls a wrapped tool would otherwise write into the log that a
  criterion reads as the agent's work.
- <a id="prune-only-after-recorded-grade"></a>**A preserved workspace drops its dependency trees
  only after a recorded grade.** `preserve` drops each `DEPENDENCY_TREES` directory, except the root
  trees that the framework built for the task (`declared_dependency_trees`). `execute`, a failed or
  refused grade, a raise and a cancel keep the whole workspace, because a later grade may need a
  tree that the agent made. A `post_run` may remove the trees, because it runs after the in-run
  grade.
- <a id="detached-grade-reads-copy"></a>**A detached grade reads a copy of `artifacts/`.** `evaluate
  RUN_DIR` and `run --resume` grade a fresh host copy (`env/workspace.py::regrade_copy`) and record
  `Grader.workspace: snapshot`, so a criterion that writes into its workspace does not change
  `artifacts/`. After a recorded grade, `artifacts/` is pruned on the host as `preserve` prunes it,
  so every later detached grade reads the same tree. The in-run grade still runs in the agent's
  workspace, so `artifacts/` holds what its criteria wrote. An operator's `--workspace` directory is
  graded in place. Measured: the copy of a 442 MB `node_modules` takes about 14 s on an APFS laptop.
- <a id="finalize-preserves-then-stops"></a>**`finalize` preserves, then stops.** The prune's
  `env.remove` fallback needs the live container for a root-owned tree on a Linux bind mount. A
  `working_dir` container is stopped first, because the stop copies its workspace to the host. Each
  step has its own `try`, and `finalize` never raises, because a raise would replace the error
  already in flight.
- <a id="every-grade-installs-lost"></a>**Every grade installs a lost declared tree again.**
  `ReinstallStep` installs a lost tree with the step that built it in the run, and a failed or
  cancelled install removes that tree. The install is not part of `adopted_build`, because the agent
  judge uses `adopted_build` and must install nothing.
- <a id="removal-leaves-path-enverror"></a>**A removal that leaves the path, or a docker upload that
  fails, is an `EnvError` on both drivers.** A stale destination would merge with the new material.
  In an exception path the clean-up error is only logged, and the error in flight is raised. A
  docker removal outside scratch runs as the image's own `USER`, because a root `rm -rf` would
  follow a directory that the agent swapped for a link.

## Alternatives rejected

- **Stage the task directory for a step, by a mount or by a copy.** Docker cannot change the
  mounts of a running container. A copy gives every file of the task folder (other answers, the
  dataset, the criteria) to a command that can run code the agent wrote; the reference is the
  part that the author declared for the grade.
- **Bind-mount the host `~/.claude`.** It puts a host path inside the environment, where the agent
  can write back to the host HOME.
- **Prune at every preserve.** A later grade cannot find a tree that the agent installed.
- **Install the lost trees in `adopted_build`.** The agent judge uses it, and it must install
  nothing.
- **A snapshot of the workspace before the in-run grade.** It costs a full copy of the tree,
  dependency trees included, before every grade that can write.
- **No prune after a detached grade.** Two detached grades would always read the same tree, but an
  `execute`-only run would keep every dependency tree on disk, and a row graded in the run is
  pruned anyway.
- **`post_run` before the grade.** A cleanup removes what the grade reads, and an absence check
  passes on the cleanup's work.
- **A separate `teardown:` field.** Every suite that uses `post_run` for cleanup would migrate.
- **A field that puts the mocks on the command PATH.** No task needs it, and 0.12.7 had none.
- **An environment variable that names a copy of the recorder log under scratch.** Each skills
  reader of `cli_mocks/calls.jsonl` must change, and a `file_matches_regex` criterion on that path
  cannot read a variable.
- **`cli_called` only.** It cannot say "nothing after the verb", the order of the calls, a gap in
  time, or the content of a file that a call names.
- **A copy-on-write clone (APFS `clonefile`, a Linux reflink).** On APFS it halves the copy time,
  but only the first detached grade of an unpruned tree needs that, and it is platform code.

## Consequences

- New staged material reaches the environment by copy or by a read-only mount that `docker run`
  makes.
- A harness that needs a file from the host HOME adds it to its own `home_files`, or to
  `login_files` when the file is a login.
- A new caller of `Environment.remove` in an exception path uses `remove_after_failure`.
