# Legacy fixtures: 0.12 run records

Records that the old CLI wrote, which the shipped readers consume: `coder-eval migrate`, the
Evalboard bridge (`task_json_view`) and the reports. They are read-only data. The replicates under
`runs/` were captured from a checkout of `UiPath/coder_eval` at commit `a07fd67a` (tagged there as
`vnext-baseline`).

The host values carry stand-ins. The user names, the Azure resource, the old repository name, the
macOS temp token, and the test tenant's user name, user id, organization name, organization id and
tenant id have stand-ins of the same length. The bot e-mail has a shorter stand-in, so the two
`result_tokens` values that it changes are computed again over the new text, as 0.12 does:
`ceil(len(result_summary) / 4)`.

| Directory | What it holds | Read by |
|---|---|---|
| `runs/` | 22 replicate directories (`task.json`, logs, judge transcripts, and the `run.json` of their run), one per observed (harness, status, driver, dialog, early-stop) group, without `artifacts/` and without files over 2 MB. `MANIFEST.json` lists them, with paths relative to this directory | `tests/contract/schema/` (the bridge gate, the reindex, the migration), `tests/unit/pipeline/test_migrate.py`, the `migrate` CLI tests, the report and grading tests |
| `migrate/` | one run with its `artifacts/`, for the `migrate` then `evaluate` round trip | `tests/contract/pipeline/test_migrate_evaluate_round_trip.py` |
| `v0_12_20/` | `runs012/`: one agentless run that the 0.12.20 CLI wrote, without `artifacts/` and the HTML renderings; `resolved_by_kind.json`: the resolved task that the 0.12.20 `TaskDefinition` dumps for each kind (see below) | `tests/contract/pipeline/test_migrate_0_12_20.py` |
| `rollups/ab/` | an agentless experiment (inputs) and the `experiment.json` and `suite.json` files that the 0.12.16 code wrote for one vNext run of it (`expected/`); 0.12.16's shapes and aggregation code equal 0.12.7's. The parity test changes one value, `tasks_measured` (ADR 0030#bridge-rollups-measure-as-run-json) | `tests/contract/schema/test_legacy_rollups_parity.py` |

Absent on purpose: `artifacts/` trees under `runs/` (size), and HTML renderings (derived).

`rollups/ab/expected/` is generated, never edited: one current run of the experiment, then the 0.12.16
code (a checkout of `UiPath/coder_eval` at `484c3d5d`, with its venv, here `$OLD`) over the run's
bridge records. The suite has
no row that fails before grading, so 0.12.7's `criterion_aggregates` equal the `SuiteVerdict` that
the bridge copies.

```bash
F=fixtures/legacy/rollups/ab
uv run coder-eval run $F/tasks/*.yaml -e $F/experiment.yaml --run-dir tmp/rollups-ab -j 4   # exits 1: the run has failed rows
$OLD/.venv/bin/python tmp/oracle_0_12_16.py tmp/rollups-ab $F/expected $F/tasks/*.yaml
```

`tmp/oracle_0_12_16.py`:

```python
"""The 0.12.16 aggregation over a vNext run's bridge records (task.json and run.json task_results).

Each row's duration_seconds is its run.json bridge duration (the execute phase plus the last
grading), because that is what a 0.12 TaskResult held; vNext's task.json holds the execute phase
alone. With task YAMLs after the two directories, 0.12.16 also computes its own suite aggregates.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

from coder_eval.models.experiment import TaskResult
from coder_eval.models.results import EvaluationResult
from coder_eval.orchestration.experiment import aggregate_results
from coder_eval.orchestration.task_loader import expand_dataset, load_task
from coder_eval.reports.markdown import write_suite_rollups

run, out = Path(sys.argv[1]), Path(sys.argv[2])
index = json.loads((run / "run.json").read_text())
results = []
for row in index["task_results"]:
    key = row["key"]
    path = run / key["variant_id"] / key["task_id"] / f"{key['replicate']:02d}" / "task.json"
    if not path.is_file():
        continue
    data = json.loads(path.read_text())
    data["duration_seconds"] = row["duration"]
    # Fields no aggregation reads, which 0.12.16's model refuses in a current task.json (backlog row).
    if (data.get("agent_config") or {}).get("permission_mode", "x") is None:
        data["agent_config"].pop("permission_mode")
    for item in data.get("post_failure_criteria_results") or []:
        if item.get("score") is None:
            item["score"] = 0.0
    for iteration in data.get("iterations") or []:
        for command in iteration.get("commands") or []:
            if command.get("result_status") == "permission_denied":
                command["result_status"] = "error"
    results.append(
        TaskResult(
            task_id=row["task_id"],
            variant_id=key["variant_id"],
            result=EvaluationResult.model_validate(data),
            duration=row["duration"] or 0.0,
            suite_id=row.get("suite_id"),
            row_id=row.get("row_id"),
            replicate_index=key["replicate"],
        )
    )
plan = json.loads((run / "plan.json").read_text())
variants = list(dict.fromkeys(t["key"]["variant_id"] for t in plan["tasks"]))
experiment = aggregate_results(
    plan["experiment_id"], plan.get("experiment_description") or "", variants, results, index["total_duration_seconds"]
)
out.mkdir(parents=True, exist_ok=True)
(out / "experiment.json").write_text(experiment.model_dump_json(indent=2))
resolved = [
    SimpleNamespace(variant_id=variant, task=expanded)
    for task_file in map(Path, sys.argv[3:])
    for expanded in expand_dataset(load_task(task_file)[0], task_file.parent)
    for variant in variants
] or None
write_suite_rollups(out, results, resolved)
for page in out.rglob("suite.md"):
    page.unlink()
```

`v0_12_20/resolved_by_kind.json` is generated, never edited: the script below, run with the venv of a
checkout of `UiPath/coder_eval` at `v0.12.20` (`$OLD/.venv/bin/python dump01220.py out.json`). A kind
whose agent judge does not validate is dumped without the judge criterion. The `none` kind does not
validate with an `initial_prompt`, so it has no entry; `runs012/` is a `none` run.

```python
import json, sys
from coder_eval.models.tasks import TaskDefinition
out = {}
base = {"task_id": "t", "description": "d", "initial_prompt": "hi",
        "run_limits": {"max_turns": 5},
        "sandbox": {"driver": "docker", "docker": {"image": "i"}},
        "success_criteria": [{"type": "file_exists", "path": "a.txt", "description": "x"},
                             {"type": "agent_judge", "description": "j", "prompt": "p", "agent": {"type": "claude-code"}}]}
for kind in ["claude-code", "codex", "opencode", "antigravity", "pi", "delegate", "none"]:
    d = dict(base, agent={"type": kind})
    try:
        t = TaskDefinition.model_validate(d)
    except Exception as e:
        d = dict(base, agent={"type": kind}); d["success_criteria"] = base["success_criteria"][:1]
        try:
            t = TaskDefinition.model_validate(d)
        except Exception as e2:
            print(kind, "skip", type(e2).__name__, str(e2)[:300]); continue
    out[kind] = t.model_dump(warnings=False, mode="json")
sim = dict(base, agent={"type": "claude-code"}, simulation={"enabled": True, "persona": "p", "goal": "g"})
try:
    out["claude-code+sim"] = TaskDefinition.model_validate(sim).model_dump(warnings=False, mode="json")
except Exception as e:
    print("sim skip", str(e)[:400])
json.dump(out, open(sys.argv[1], "w"), indent=1, default=str)
print(list(out))
```
