# 0012. The grade environment and its integrity record

## Context

While the agent runs, the grading material (the criteria, the reference and the dataset rows) is
not in its environment (arch#rule-grading-material-never). A grade needs an
environment after the agent is done. Docker cannot add a mount to a running container. A root agent
can replace any system tool before the grade runs, and a snapshot carries such a change.

## Decision

- <a id="grading-material-absent-while"></a>**Grading material is absent while any agent process can
  be alive.** The material stays on the host until the agent's process tree is reaped and the
  environment is swept. Then it arrives as a copy under `<scratch>`, and `close()` removes every
  copy before it stops an environment that it owns.
- <a id="grade-isolation-fresh-grades"></a>**`grade_isolation: fresh` grades in a new container from
  a commit of the execute one.** By default the grade runs in the execute container after the reap
  and `sweep()`. `fresh` is for an agent that nobody vouches for: no agent process can run where the
  material is.
- <a id="post-run-runs-after"></a>**`post_run` runs after the grade, once the material is removed,
  and before the preserve.** So the grade sees the agent's work, and `artifacts/` holds what
  `post_run` left. A `post_run` command can run code that the agent wrote, so the reference must not
  be staged while it runs: `grade_env.post_run_after_grade` removes the staged reference path first,
  and if the removal fails, no command runs. A sweep follows a non-empty `post_run`, which runs as
  the image's `USER`, so a process that it leaves behind is dead before the preserve.
- <a id="one-grade-three-ways"></a>**One `grade()`, three ways to obtain its environment.** (a) The
  live run grades in its own environment or one restored from it. (b) `evaluate <run_dir>` and `run
  --resume` start a container of the recorded image and refuse a known digest that is not the
  executed one. (c) `driver: tempdir` has no boundary, and the record says so.
- <a id="grade-commands-run-as-agent"></a>**A grade command runs as the agent's uid.** Under docker,
  `Workspace.run` runs a `run_command` or a vendor criterion's command as the agent, with the
  agent's HOME, so under a uid the agent-written code that it runs cannot change a root-owned file,
  the staged reference included. The workspace is the agent's then: the in-run grade follows a
  hand-over (ADR 0010#hand-over-gives-agent), and a detached grade hands its copy over first. A
  grade command leaves no process before the next criterion: docker kills every agent-user process
  but the spared session adapter; tempdir kills the command's process group, on POSIX only.
  Accepted: that code can read the reference and forge its own result (`SECURITY.md`), and a tempdir
  child that left the group survives.
- <a id="grade-runs-own-tools"></a>**The grade runs its own tools from a read-only grader layer.** A
  pinned static `busybox` volume is mounted read-only before the agent starts. Every container read,
  the sweep, every copy-in and the shell of a `run_command` run on that layer, so a replaced
  `/bin/sh` cannot answer for a grade. The tools that a grade command names (`grep`, `python3`,
  `uip`) resolve on the workspace's own PATH, and the layer is not on it: the command tests the
  toolchain that its author wrote it for. Accepted: the agent can shadow such a tool, and a root
  agent can replace it (`SECURITY.md`).
- <a id="grade-integrity-records-what"></a>**`Grade.integrity` records what changed outside the
  workspace when the task asks, and gates nothing.** On Docker's containerd image store `docker
  diff` walks the whole image, and the grade waits for it. Measured: about 0.8 s on an idle host,
  and up to about 12 s on a busy daemon. So only an in-run docker grade of a task that sets
  `sandbox.docker.integrity` takes it. In every other grade `integrity` is `None`, unmeasured: a
  detached grade's container is not the one the agent ran in. A grade command waits for the diff, so
  what it writes is not in the record; a new grade-time write outside the masks goes through
  `Workspace.run`, or it can appear there.
- <a id="docker-read-proves-it-ran"></a>**Every docker read proves that its script ran.** A read
  ends with a marker and the script's exit code (`EXIT_TRAILER`); no marker is an `EnvError`. The
  last marker counts and `read` sends the file through `base64`, so no agent file fakes it.
- <a id="verify-reference-checks-staged"></a>**`verify_reference` refuses any write into the staged
  reference, `__pycache__` included.** Locally the staged copy shares a filesystem with the agent's
  workspace.
- <a id="enverror-grade-leaves-row"></a>**An `EnvError` in a grade leaves the row ungraded.**
  `check_one` raises the whole `EnvError` family again, because an environment fault is not a
  verdict about the agent. A grade command that could not start is such a fault (`Environment.exec`
  with `raise_unstarted`); a command that started and passed its `timeout` is a scored result. No
  grade is appended, and `evaluate` or `run --resume` grades the row again.
- <a id="between-turns-check-stages"></a>**A between-turns check stages no grading material.** The
  agent runs again in the same environment, so a criterion that copied `$REFERENCE_DIR` into the
  workspace would hand the next turn the answer. With `final=False`, `prepare_grade` points
  `$REFERENCE_DIR` at `UNSTAGED_MATERIAL_PATH`, which nothing creates.
- <a id="grade-command-gets-plugin"></a>**A grade command gets the plugin folders as
  `PLUGIN_DIRS`.** The plugin under test is the agent's material, not grading material, and a grader
  that runs the skill's own script must find it. `prepare_grade` sets `PLUGIN_DIRS` to the build's
  plugin folders as the grade environment sees them, for the final grade and between turns. A build
  without a staged plugin sets none, and so does every detached grade, because it stages no plugin.
- <a id="final-grade-ends-dialog"></a>**The final grade is the dialog's end-of-dialog check.** The
  driver runs the criteria only after each agent turn, under `every_turn` and `both`, and never once
  more at the end: a second pass would pay every judge twice and record only the second cost.
  `end_of_dialog` asks the grader nothing during the dialog.
- <a id="stored-run-directory-untrusted"></a>**A stored run directory is untrusted, and grading it
  needs consent.** `pipeline/recorded_gate.py::recorded_commands` lists what grading a stored plan
  would make this host do, and `evaluate RUN_DIR` refuses a non-empty list without
  `--allow-recorded-commands`. With `mock_path_dirs`, the list names each registered workspace step,
  because a crafted plan can put a `uip` of `artifacts/` on a step's PATH. A task file that the
  operator passes is not gated.
- <a id="plan-refuses-extra-mount"></a>**`plan` refuses an extra mount over the grading material.**
  Under docker, `resolve/checks.py::validate_mount_sources` refuses an `extra_mounts` source that
  is, holds or sits inside a `grading_paths` entry, `..` included.

## Alternatives rejected

- **A read-only mount of the material.** The agent can still list and copy it while it runs.
- **`fresh` as the guard against a replaced toolchain.** A snapshot carries a replaced `/bin/sh`.
- **Leaving `$REFERENCE_DIR` unset between turns.** `rm -rf "$REFERENCE_DIR/build"` becomes `rm -rf
  /build`.
- **An ignore list for `__pycache__` in `digest_tree`.** A surviving process could plant a forged
  `.pyc`.
- **Consent from the stored plan's own word.** A crafted plan names only read-only criteria.
- **The grader layer first on a grade command's PATH.** Each BusyBox applet then shadows the image's
  tool of the same name. A GNU option fails (`grep: unrecognized option: include=*.flow`), and a
  negative check such as `! grep -rq X --include='*.flow' .` passes, because `grep` exits 2.
- **A fixed path for the plugins, such as `/work/plugins/<i>`.** A mount under the workspace is in
  the agent's writable tree and in the scope of the integrity record.
- **A BusyBox ctime walk in place of `docker diff`.** It is about 2.5 times faster on a local
  daemon, but it still walks the whole image, and it reports a deleted file as its changed
  directory.
- **The diff for a root agent only.** The nightly runs every task as root, so it saves nothing
  there.
- **A `started` field on `CommandResult`.** It changes `execution.json` and `stream.jsonl` and their
  schemas for a fact that no reader of a record needs; the raise in `EnvWorkspace.run` is the same
  with or without it.

## Consequences

- The execute and grade order is sweep, `prepare_grade`, each checker (a grade command followed by
  its cleanup), `close()`, the removal, `post_run`, sweep; Detector B holds that no material is
  visible while `post_run` runs.
- A stored grade is not scored again by a later version.
