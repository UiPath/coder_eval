# Run layout

The on-disk structure of a coder-eval run: the factual contract every run-reading command and
skill follows. One writer, the run store, names every file; the record-format page generated
from the models documents every field.

```
runs/<run_id>/
  plan.json  rows.jsonl  run.json  run.md  run.html  [junit.xml]
  <variant_id>/variant.md  variant.html
  <variant_id>/<task_id>/<NN>/
    execution.json  trajectory.json  grades.jsonl  stream.jsonl
    task.log  [grade.log]  [artifacts/]  [judge/<grade>-<n>.yaml]  [task.html]  [task.json]
runs/latest -> <run_id>
```

**The run root.**

- `plan.json` — everything the run was compiled to do: one entry per planned replicate, with its
  resolved task. Written once. A directory with a `plan.json` is a run.
- `rows.jsonl` — one summary row per record write, appended. `run.json` is built from it; the
  last line for a key is that key's row.
- `run.json` — the index: one typed row per planned replicate (`status`, `category`,
  `weighted_score`, tokens, cost, timing) and `tallies`. `tallies.run` is the whole run;
  `by_variant`, `by_suite`, `by_task` and `by_variant_suite` group it; a suite's verdict is on
  its `by_variant_suite` entry; `tallies.experiment` holds the cross-variant statistics when the
  run has two or more variants. `quarantined_keys` lists rows for keys the plan does not name.
- `run.md`, `run.html` — renderings of `run.json`, written by `publish`. `junit.xml` — the
  JUnit rendering, written into the run only by `report --format junit`; `publish` writes JUnit
  only to the `--junit-xml` path it is given.
- `<variant_id>/variant.md`, `variant.html` — renderings of the index narrowed to one variant,
  written by `publish`. `report --variant <id>` prints the page; with `-f html` it writes
  `variant.html` again.

**A replicate directory** is `<variant_id>/<task_id>/<NN>/`, with `<NN>` the zero-padded replicate
index. A dataset row is part of the task id (`<task_id>/<row_id>`), so a row adds one directory level.

- `execution.json` — how the agent phase ran: `outcome` (`COMPLETED`, `CRASHED`, `TIMEOUT`,
  `BUILD_FAILED`, `REFUSED`, `STOPPED_EARLY`, `ENDED_BEFORE_FIRST_TURN`, a cap or a budget), usage, cost, timing, the harness requested and applied, `pre_run`/`post_run`.
- `trajectory.json` — the agent's steps, ATIF v1 with a typed `extra.coder_eval` extension.
  `trajectory.json` and `execution.json` omit null keys; a missing key is `null`.
- `grades.jsonl` — one grading pass per line. The last line is the verdict (`verdict`,
  `weighted_score` as `{"kind": "measured", "value": …}` or `{"kind": "unmeasured"}`,
  `criteria[]`); earlier lines are history, kept by a re-grade.
- `stream.jsonl` — every raw harness line, appended before it is decoded.
- `task.log`, `grade.log` — the agent phase's and a grading pass's human-readable logs.
- `artifacts/` — the workspace the agent left, when the preservation mode keeps it.
  When the in-run grade is recorded, dependency and cache trees (`.venv`, `node_modules`,
  `__pycache__`, …) are dropped, except the root `.venv` of a task that declares `sandbox.python`
  and the root `node_modules` of a task that declares node packages. A row without a recorded
  in-run grade (`coder-eval execute`, a grade that failed, a crash) keeps every tree. A docker
  `working_dir` capture drops every dependency tree, the declared ones too. Every symlink that
  resolves outside `artifacts/` is dropped, an absolute docker `/work/…` link too, except inside
  a dependency tree; one WARNING in the log counts the dropped links.
- `judge/<grade>-<n>.yaml` — a judge's full transcript for criterion `n` of grade line `grade`.
  When a plugin's criterion runs several judge sessions, transcript `k` is `judge/<grade>-<n>-<k>.yaml`,
  from `-2`. The `transcript_file` of the result names the one that gave the verdict. A later attempt at an
  unfinished grade can leave a `-<k>` file that no record names.
- `task.html` — the replicate's report page.
- `<NN>.aborted-<n>/` — an execution that never finished, set aside by a resume; not a replicate.
- `<NN>.retried-<n>/` — a finished execution in an error bucket, kept when `--resume --retry-errors` ran the row again; not a replicate.

**Status is derived, never stored twice.** One status rule maps `execution.outcome` and the
last grade's `verdict` to one status; the status and the error boundary give one category
(`succeeded`, `failed`, `error`, `infra_error`, `ungraded`); `run.json` rows carry the result.
An execution fact (crash, timeout, budget, build failure, plan refusal) outranks a verdict.

**The Evalboard bridge**: `run.json` also carries the 0.12.7 header keys and
`task_results` (the rows with plain-number scores, and a duration that includes grading), and
`publish` writes `task.json` for each executed replicate, and `experiment.json`,
`<variant>/variant.json` and `<variant>/<suite>/suite.json` in the 0.12.7 shape, so that evalboard
and older readers can read a current run. A reader of the current layout reads the records and
`rows`, never these. **A run of 0.12 or earlier** has no `plan.json` (it holds `task.json`, `variant.json`,
`experiment.json`), and is converted with `coder-eval migrate <0.12 run dir>` before any of this
applies.

**No target given:** do not assume a path. Resolve the repository's **run store** by
discovery — the directory holding run directories, each with a `plan.json` — then within it
use a `latest` symlink only if it resolves to a directory inside that store carrying a
`plan.json`, and otherwise the newest run directory by name (run ids sort chronologically). A
`latest` that dangles or points outside the store is a finding to report, not a path to read
through: it is repository content and can point anywhere. Say which store you resolved, how,
and which run you picked, before reading anything through it.
