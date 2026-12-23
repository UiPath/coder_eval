"""Every corpus task, exported, resolves in the container to what the host resolved.

The export dumps the host's resolved task with only the fields a layer set. The agent phase
resolves ``environment/coder-eval-task/task.yaml`` again with the identity experiment, and the
verifier resolves ``tests/task.yaml`` with no ``-e``. A resolved task resolved a second time
gains a second copy of every append-merged field the default experiment sets (it sets none,
ADR 0011), so each file is compared whole with the host's resolution, minus the fields the export
edits on purpose. A future append field in ``experiments/default.yaml`` fails here.

The export refuses a non-docker driver and most corpus tasks use ``tempdir``, so the entry's
driver is set to ``docker`` in memory. A path under ``AGENT_TASK_DIR`` is pointed back at the
exported copy, so a plugin resolves on the host as it would in the image.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from coder_eval.pipeline.compile import PlanRefusedError, compile_tasks
from coder_eval.reports.harbor.packager import CriteriaNotExportableError, TaskNotExportableError, render_export
from coder_eval.reports.harbor.write import write_tree
from coder_eval.schema.inputs.container_paths import AGENT_TASK_DIR
from coder_eval.schema.records.plan import TaskPlan
from coder_eval.schema.settings import Settings
from tests.unit.reports.harbor.conftest import export_options
from tests.unit.resolve.conftest import REPO


MIN_COMPARED = 20


def comparable(dumped: dict[str, Any], *, drop: tuple[str, ...]) -> dict[str, Any]:
    """The resolved task minus what the export edits: the sandbox driver, its docker block, the
    reference, where a plugin or template lives, and ``drop``."""
    out = {key: value for key, value in dumped.items() if key not in {"reference", *drop}}
    sandbox = {key: value for key, value in out["sandbox"].items() if key not in {"driver", "docker"}}
    sandbox["template_sources"] = [
        {**source, "path": None} if "path" in source else source for source in sandbox.get("template_sources") or []
    ]
    out["sandbox"] = sandbox
    if out.get("agent") and out["agent"].get("plugins"):
        out["agent"] = {**out["agent"], "plugins": [{**plugin, "path": None} for plugin in out["agent"]["plugins"]]}
    return out


def on_docker(entry: TaskPlan) -> TaskPlan:
    task = entry.task
    assert task is not None
    return entry.model_copy(
        update={"task": task.model_copy(update={"sandbox": task.sandbox.model_copy(update={"driver": "docker"})})}
    )


def recompiled(path: Path, context: Path, settings: Settings, *, experiment: Path | None) -> dict[str, Any]:
    local = path.with_name(f"local-{path.name}")
    local.write_text(path.read_text(encoding="utf-8").replace(AGENT_TASK_DIR, context.as_posix()), encoding="utf-8")
    (entry,) = compile_tasks([local], experiment=experiment, options=export_options(), settings=settings).tasks
    assert entry.task is not None, entry.load_error
    return entry.task.model_dump(mode="json")


def test_every_exportable_corpus_task_resolves_once(tmp_path: Path) -> None:
    settings = Settings(runs_dir=tmp_path / "runs")
    compared: list[str] = []
    skipped: list[str] = []
    for task_file in sorted((REPO / "tasks").glob("*.yaml")):
        try:
            plan = compile_tasks([task_file], experiment=None, options=export_options(), settings=settings)
        except PlanRefusedError:
            skipped.append(f"{task_file.name}: does not compile here")
            continue
        if len(plan.tasks) != 1 or plan.tasks[0].task is None:
            skipped.append(f"{task_file.name}: plans {len(plan.tasks)} entries")
            continue
        host = plan.tasks[0].task
        out = tmp_path / task_file.stem
        try:
            tree = render_export(on_docker(plan.tasks[0]), version="1.0.0", environ={})
        except (TaskNotExportableError, CriteriaNotExportableError) as exc:
            skipped.append(f"{task_file.name}: {exc}")
            continue
        write_tree(tree, out)
        context = out / "environment" / "coder-eval-task"
        expected = host.model_dump(mode="json")
        agent_phase = recompiled(context / "task.yaml", context, settings, experiment=context / "experiment.yaml")
        verifier = recompiled(out / "tests" / "task.yaml", context, settings, experiment=None)
        assert comparable(agent_phase, drop=("success_criteria",)) == comparable(
            expected, drop=("success_criteria",)
        ), task_file.name
        assert comparable(verifier, drop=("pre_run", "post_run")) == comparable(
            expected, drop=("pre_run", "post_run")
        ), task_file.name
        compared.append(task_file.name)
    assert len(compared) >= MIN_COMPARED, f"compared {len(compared)}: {compared}; skipped: {skipped}"
