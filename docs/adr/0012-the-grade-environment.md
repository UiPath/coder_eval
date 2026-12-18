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
  copy before it stops an environment that it owns. The recorder log that the final grade writes
  into the workspace is the agent's own output, not grading material, and it arrives after the
  sweep (ADR 0011#final-grade-writes-recorder-log).
- <a id="grade-isolation-fresh-grades"></a>**`grade_isolation: fresh` grades in a new container from
  a commit of the execute one.** By default the grade runs in the execute container after the reap
  and `sweep()`. `fresh` is for an agent that nobody vouches for: no agent process can run where the
  material is.
- <a id="post-run-runs-after"></a>**`post_run` runs after the grade, once the material is
  removed.** A `post_run` command can run code that the agent wrote, so the reference must not be
  staged while it runs. `grade_env.post_run_after_grade` removes the staged reference path before
  the first command, also when the grade's own `close()` failed; if the removal fails, no command
  runs. After a non-empty `post_run` a sweep runs, because `post_run` runs as the image's `USER`:
  a process that it leaves behind is dead before the preserve. The grade gets the report of the
  sweep after the turns.
- <a id="one-grade-three-ways"></a>**One `grade()`, three ways to obtain its environment.** (a) The
  live run grades in its own environment or one restored from it. (b) `evaluate <run_dir>` and `run
  --resume` start a container of the recorded image and refuse a known digest that is not the
  executed one. (c) `driver: tempdir` has no boundary, and the record says so.
- <a id="grade-commands-run-as-agent"></a>**A grade command runs as the agent's uid.** Under
  docker, `Workspace.run` runs a `run_command` or a vendor criterion's command as the agent, so
  agent-written code that a grade command runs can write only what the uid can write: the
  workspace, HOME, `/tmp`, `/dev/shm` and an image directory that the uid owns (the SkillsBench
  `/verifier`, for example). It cannot change a root-owned file, the staged reference included.
  `post_run` runs as the image's `USER` ([post-run-runs-after](#post-run-runs-after)). The
  workspace is the agent's when a grade command runs: the in-run grade follows a hand-over
  (ADR 0010#hand-over-gives-agent), and a detached grade hands the workspace over before it grades
  and gives it back after. Each grade command gets `HOME=/root`, handed over: a detached grade
  runs the recorded image's handed-over copy (ADR 0010#uid-runs-handed-over-image), so its
  hand-over chowns only what the framework wrote. Accepted: a
  command that runs agent-written code (for example `pytest` with a planted `conftest.py`) can read
  the staged reference and forge its own result, under any user, so a `run_command` pass is
  evidence that the agent controls. A grade command leaves no process: each driver kills what the
  command started before the next criterion runs. Under docker that is the agent-user kill, which
  leaves the spared session adapter; under tempdir it is the command's process group, on POSIX
  only. Accepted: under tempdir a child that left the group (`setsid`) survives.
- <a id="grade-runs-own-tools"></a>**The grade runs its own tools from a read-only grader layer.** A
  pinned static `busybox` volume is mounted read-only before the agent starts. Every container read,
  the sweep, every copy-in and the shell of a `run_command` run on that layer, so a replaced
  `/bin/sh` cannot answer for a grade. The tools that a grade command names (`grep`, `python3`,
  `uip`) resolve on the workspace's own PATH, and the layer is not on it: the command tests the
  toolchain that its author wrote it for. Accepted: under any user, the agent can shadow such a
  tool from a workspace directory that is on that PATH (`node_modules/.bin`, the venv, a mock
  directory), as it can for `python3` or `node` and as it can plant code that the command runs
  ([grade-commands-run-as-agent](#grade-commands-run-as-agent)). No record names a shadowing tool.
  A root agent can also replace an image tool, and, with `sandbox.docker.integrity`,
  `Grade.integrity` names that path.
- <a id="grade-integrity-records-what"></a>**`Grade.integrity` records what changed outside the
  workspace when the task asks, and gates nothing.** On Docker's containerd image store `docker diff`
  walks the whole image, not only the container's changes: about 0.8 s for 51,000 files on an idle
  host. On the nightly's busy daemon a docker grade whose only criterion took 1 ms took 11.6 to
  12.4 s. The grade record holds its result, so a grade waits for it. A final docker grade
  therefore takes the diff only when `sandbox.docker.integrity` is true; otherwise `integrity` is
  `None`, unmeasured. A detached grade (`run --resume`, `evaluate`) records `None`, because its
  container is not the one the agent ran in. A trivial agentless docker grade on a local daemon takes about 410 ms without
  the diff and about 1,170 ms with it. With the diff, the grade records each `docker diff` path
  outside the workspace, and a grade command waits for the diff, so what the command writes is not
  in the record. A suite that must fail on such a change sets the field and adds a criterion. Under
  `tempdir` `integrity` is `None`: nothing measured it. A new grade-time write outside the masks
  goes through `Workspace.run`, or it can appear in the record.
- <a id="docker-read-proves-it-ran"></a>**Every docker read proves that its script ran.** A read
  ends with a marker and the script's exit code (`EXIT_TRAILER`); no marker is an `EnvError`. The
  last marker counts and `read` sends the file through `base64`, so no agent file fakes it.
- <a id="verify-reference-checks-staged"></a>**`verify_reference` refuses any write into the staged
  reference, `__pycache__` included.** Locally the staged copy shares a filesystem with the agent's
  workspace. Every criterion environment carries `CHECKER_ENV`, so a checker that imports a helper
  from `$REFERENCE_DIR` writes no bytecode.
- <a id="enverror-grade-leaves-row"></a>**An `EnvError` in a grade leaves the row ungraded.**
  `check_one` raises the whole `EnvError` family again, because an environment fault is not a
  verdict about the agent. A grade command that could not start is such a fault: `EnvWorkspace.run`
  calls `Environment.exec` with `raise_unstarted=True`, so a spawn that failed (its env file
  included), or under docker a pid that neither the pid line nor the `pgrep` fallback found while
  the command still runs, raises its `EnvError`; such a command may have run in part, and the
  re-grade runs it again. A command that started and passed its `timeout` is a scored result. No
  grade is appended, and `evaluate` or `run --resume` grades the row again.
- <a id="between-turns-check-stages"></a>**A between-turns check stages no grading material.** The
  agent runs again in the same environment, so a criterion that copied `$REFERENCE_DIR` into the
  workspace would hand the next turn the answer. With `final=False`, `prepare_grade` points
  `$REFERENCE_DIR` at `UNSTAGED_MATERIAL_PATH`, which nothing creates.
- <a id="grade-command-gets-plugin"></a>**A grade command gets the plugin folders as
  `PLUGIN_DIRS`.** The plugin under test is the agent's material, not grading material: the agent
  can read it while it runs. A grader that runs the skill's own script must find it. `prepare_grade`
  sets `PLUGIN_DIRS` to the build's plugin folders as the grade environment sees them, in
  declaration order, joined by the PATH separator of that environment (`:` in a container,
  `os.pathsep` on the host). It does this for the final grade and between turns. A build without a
  staged plugin sets no `PLUGIN_DIRS`. Every detached grade (`evaluate`, `run --resume`, and the
  Harbor export's verifier, which runs `evaluate`) stages no plugin, so it sets none. Under docker
  a folder holds only `skills/<skill name>/` and `.claude-plugin/plugin.json`, so a grader can rely
  only on paths under `<folder>/skills/<skill name>/` on every driver. A folder whose path holds
  the separator is named as it is, so a reader that splits the value gets two names, as with `PATH`.
- <a id="final-grade-ends-dialog"></a>**The final grade is the dialog's end-of-dialog check.** The
  driver runs the criteria only after each agent turn, under `every_turn` and `both`, and never once
  more at the end, because the final grade runs every criterion with the material staged. A second
  pass at the end would pay every judge twice, record only the second cost, and leave its command
  writes for the final grade. `end_of_dialog` asks the grader nothing during the dialog.
- <a id="stored-run-directory-untrusted"></a>**A stored run directory is untrusted, and grading it
  needs consent.** `pipeline/recorded_gate.py::recorded_commands` lists what grading a stored plan
  would make this host do, and `evaluate RUN_DIR` refuses a non-empty list without
  `--allow-recorded-commands`. With `mock_path_dirs`, the list names each registered workspace step,
  because a crafted plan can put a `uip` of `artifacts/` on a step's PATH. A task file that the
  operator passes is not gated.
- <a id="plan-refuses-extra-mount"></a>**`plan` refuses an extra mount over the grading material.**
  Under docker, `resolve/checks.py::validate_mount_sources` refuses an `extra_mounts` source that
  is, holds or sits inside a `grading_paths` entry, `..` included. A source that reaches the
  material through a bind mount, a hard link or a later symlink swap passes; `SECURITY.md` lists
  this residual.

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
  the agent's writable tree and in the scope of the integrity record, and the framework stages
  nothing under the workspace. A second fixed path elsewhere
  repeats `CONTAINER_SKILLS_DIR/<key>`, whose key is the digest of the content, so only the build
  knows it.
- **A BusyBox ctime walk in place of `docker diff`.** It is about 2.5 times faster on a local daemon, but it
  still walks the whole image, and it reports a deleted file as its changed directory.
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
