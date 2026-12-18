"""Load the experiment, then compile the task files under it: the one recipe every command uses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType

import yaml

from coder_eval.pipeline.run_layout import run_id_at
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, PlanError, PlanErrors, compile_plan
from coder_eval.resolve.render import render_plan
from coder_eval.schema.settings import HarnessSettings, Settings


class PlanRefusedError(ValueError):
    """The task set compiles to no plan. The message is the text a command prints; ``errors`` holds
    each refusal of the compile, and is empty when the experiment did not load."""

    def __init__(self, text: str, errors: tuple[PlanError, ...] = ()) -> None:
        super().__init__(text)
        self.errors = errors


class ExperimentLoadError(PlanRefusedError):
    """The experiment, or the default it merges over, did not load. The message names it and why."""


def compile_tasks(
    task_files: Sequence[Path],
    *,
    experiment: Path | None,
    options: PlanOptions,
    settings: Settings,
    harness_settings: Mapping[str, HarnessSettings] = MappingProxyType({}),
    resumed: Plan | None = None,
    run_id: str | None = None,
) -> Plan:
    """The plan for ``task_files`` under ``experiment`` (``None`` is the default).

    ``$VAR`` references in the experiment expand from ``options.environ``. With ``resumed`` the plan
    takes that stored plan's run id, compile time and ``max_parallel``, as a resumed run keeps its
    own; without it the plan is stamped with the time of the compile and takes ``options``'
    ``max_parallel``. ``run_id`` names the run instead of the compile time; ``resumed`` wins over it.
    ``harness_settings`` is each kind's own, for `preflight`.

    Raises:
        ExperimentLoadError: the experiment is missing, is not YAML, or is not a valid definition.
            Any other error from the load is not caught.
        PlanRefusedError: a task does not compile; the message is the rendered refusals.
    """
    try:
        loaded, default_experiment = load_experiments(experiment, environ=options.environ)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ExperimentLoadError(f"Failed to load experiment ({experiment or 'the default'}): {exc}") from exc
    if resumed is not None:
        run_id, created_at = resumed.run_id, resumed.created_at
        options = options.model_copy(update={"max_parallel": resumed.max_parallel})
    else:
        now = datetime.now(UTC)
        run_id, created_at = run_id or run_id_at(now.astimezone()), now
    result = compile_plan(
        list(task_files),
        experiment=loaded,
        default_experiment=default_experiment,
        options=options,
        settings=settings,
        run_id=run_id,
        created_at=created_at,
        harness_settings=harness_settings,
    )
    if isinstance(result, PlanErrors):
        raise PlanRefusedError(render_plan(result), result.errors)
    return result
