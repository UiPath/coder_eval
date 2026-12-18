# 0011. Material, HOME and the workspace lifecycle

## Context

Some staged material must reach a step without reaching the agent: the grading material reaches
the grade only after the agent's process tree is gone (arch#rule-grading-material-never). Docker
cannot change the mounts of a running container. The preserved workspace must stay small without hiding a dependency tree from a later
grade. See arch#workspace-builder-workspace-protocol.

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
- <a id="post-run-belongs-execute"></a>**`post_run` runs once, after the last grade in its
  environment.** In `run` it runs after the in-run grade, after the staged material is removed,
  and before the preserve. So the grade sees the agent's work, and `artifacts/` sees what
  `post_run` left. In `execute` no grade runs, so it runs at the end of the execute phase, and a
  later detached grade sees what it left. `evaluate <task> <dir> --copy` grades the copy, then runs
  it there. A failed `post_run` is logged and never fails the row. A cancel skips it. When the
  in-run grade records nothing (it raised, a judge escalated, or the sweep did not run),
  `post_run` still runs, because a cleanup or a released lock must not wait; a later
  `run --resume` then grades what `post_run` left.
- <a id="login-files-ones-harness"></a>**The login files are the ones the harness lists in its
  contract.** `HarnessContract.home_files` lists HOME-relative paths, and
  `CODER_EVAL_NO_CLAUDE_MOUNT` empties it. Under an isolated driver, `HomeStep` merges them into the
  image's own HOME and never overrides `HOME`. Only a Claude container gets the Claude login, and
  nothing else of `~/.claude` enters any container.
- <a id="capture-drops-harness-home"></a>**A `working_dir` capture drops the private HOME folders and
  files of every registered harness, which their contracts name.** The core list keeps only the generic
  credential stores. Each harness names its own folders and files (`HarnessContract.home_dirs`, and
  the top folder of each `home_files` path), and the capture drops the union over every registered harness,
  so a third-party harness is covered and an image that bakes another harness's login does not leak
  it. A name matches at any path depth, as every capture-ignore name does.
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
  lines, which `cli_called` also reads, so a criterion command written for the 0.12.x log reads
  the same records. Only a final grade writes it, never a between-turns check, because no turn
  follows a final grade. It first removes `cli_mocks/`, so a log that the agent wrote never
  reaches a checker; a failed removal fails the grade. It writes no log after a read of the live
  log that never recovered (`unreadable_reason`). A failed write, which the agent can cause, logs
  one warning and removes `cli_mocks/` again, so it leaves no log. A checker then reports a
  missing log, and does not grade a partial or forged one. With no stream it leaves
  `cli_mocks/` as it is, so an adopted directory or a migrated run keeps its
  own log. `evaluate <run> --workspace <dir>` grades in place, so with a stream it replaces that
  directory's `cli_mocks/`. The log is the agent's own output, not `GradeMaterial`. It stays in
  the workspace, so `artifacts/` holds it. Under `grade_isolation: fresh` it goes into the grade
  container's workspace: a bind-mounted workspace is the shared one, and a `working_dir` image's
  copy is thrown away with that container. The copy holds the agent's calls and, in a dialog
  task, a between-turns criterion's calls to a recorded tool, because those reach the live log
  before the next attempt reads it. The final grade's own calls go to the live log after the last
  attempt read it, so they stay out (the 0.12.x log holds both). Glob criteria skip `cli_mocks` (the
  default ignore set), and a literal path still reads it.
- <a id="commands-run-on-environment-path"></a>**`pre_run` and `post_run` run on the environment's
  own PATH.** The framework puts the `mock_path_dirs` entries and the `record_cli` shims on the PATH
  of the agent and of each criterion command, not on the PATH that it gives a `pre_run` or
  `post_run` command. A seed that calls a wrapped tool would otherwise write into the log that a
  criterion reads as the agent's work. Under docker, a command that starts a login or interactive
  shell itself (`bash -lc …`, `bash -ic …`) reads the image HOME's profiles, which `HomeStep`
  wrote with the prepend, and so sees the mocks.
- <a id="prune-only-after-recorded-grade"></a>**A preserved workspace drops its dependency trees
  only after a recorded grade.** `preserve` drops each `DEPENDENCY_TREES` directory, except the root
  trees that the framework built for the task (`declared_dependency_trees`). `execute`, a failed or
  refused grade, a raise and a cancel keep the whole workspace, because a later grade may need a
  tree that the agent made. A `post_run` may remove the trees, because it runs after the in-run
  grade. A detached grade of `artifacts/` prunes it on the
  host after the grade of its copy is recorded; a tree the host cannot remove is kept, with a
  warning.
- <a id="detached-grade-reads-copy"></a>**A detached grade reads a copy of `artifacts/`.**
  `evaluate RUN_DIR` and `run --resume` copy `artifacts/` to a fresh host temp
  directory (links kept as links, a link that resolves into `artifacts/` re-pointed into the copy,
  a link that the host cannot resolve left as it is, sockets and other special files left out with a warning), grade the copy, record
  `Grader.workspace: snapshot`, and remove the copy after the grade environment stops. So no
  criterion writes into `artifacts/`. After a recorded grade, `artifacts/` is pruned on the host as
  `preserve` prunes it, so a row's tree after its first recorded grade does not depend on which
  grade it was, and every detached grade after that reads the same tree. The first detached grade
  of an `execute`-only row can see an undeclared dependency tree that later grades do not, as for a
  row graded in the run. A declared tree that the grade reinstalls (a `working_dir` row's `.venv`)
  lands in the copy, so each detached grade of such a row installs it again. The in-run grade still
  runs in the agent's workspace, so `artifacts/` holds what its criteria wrote. An absolute path
  inside a file still names `artifacts/` (under `tempdir`, a kept `.venv`'s console-script
  shebangs), so a tool that follows it can write there. Under a root image on a Linux host, a
  root-owned file in `artifacts/` that the host user cannot read fails the copy, and what the
  grade writes as root stays in the temp directory with a warning, because only a uid image's
  workspace is given back at `stop()`. An operator's `--workspace` directory is graded in place.
  An unfiltered copy of a 38 000-file, 442 MB `node_modules` takes about 14 s on an APFS laptop; a
  typical `artifacts/` copies in under a second.
- <a id="finalize-preserves-then-stops"></a>**`finalize` preserves, then stops.** The prune's
  `env.remove` fallback needs the live container for a root-owned tree on a Linux bind mount. Each
  step has its own `try`, and `finalize` never raises, because a raise would replace the error
  already in flight.
- <a id="every-grade-installs-lost"></a>**Every grade installs a lost declared tree again.**
  `ReinstallStep` installs a lost tree with the step that built it in the run, and a failed or
  cancelled install removes that tree. The install is not part of `adopted_build`, because the agent
  judge uses `adopted_build` and must install nothing.
- <a id="removal-leaves-path-enverror"></a>**A removal that leaves the path, or a docker upload that
  fails, is an `EnvError` on both drivers.** In an exception path the clean-up error is logged and
  the error in flight is raised; otherwise it raises, because a stale destination would merge with
  the new material. A docker removal outside scratch runs as the image's own `USER`, because a root
  `rm -rf` would follow a directory that the agent swapped for a link.
- <a id="mockpathstep-follows-no-link"></a>**`MockPathStep` follows no link out of the workspace.**
  On a detached grade the agent controls `mocks/`, so a link could make the grade change the mode of
  a host file. The step sets the execute bit only on a plain file, and skips a mock directory that
  resolves out of the workspace.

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
- **An environment variable that names a copy of the recorder log under scratch.** Each of the 8
  skills readers of `cli_mocks/calls.jsonl` must change, and the 2 `file_matches_regex` criteria
  on that path cannot read a variable.
- **`cli_called` only.** It cannot say "nothing after the verb", the order of the calls, a gap in
  time, or the content of a file that a call names.
- **A copy-on-write clone (APFS `clonefile`, a Linux reflink).** Half the time of a plain copy on
  APFS, for platform code that only the first detached grade of an unpruned tree needs.

## Consequences

- New staged material reaches the environment by copy or by a read-only mount that `docker run`
  makes.
- A harness that needs a file from the host HOME adds it to its own `home_files`.
- A new caller of `Environment.remove` in an exception path uses `remove_after_failure`.
