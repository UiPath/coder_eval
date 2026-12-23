"""Shared builders for the resolve tests: the repository root, task YAML, and a plugin root."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from coder_eval.harness.registry import settings_models
from coder_eval.resolve.layers import apply_cli_overrides, resolve_task_for_variant
from coder_eval.resolve.options import PlanOptions
from coder_eval.schema.inputs.experiment import ExperimentDefaults, ExperimentDefinition, ExperimentVariant
from coder_eval.schema.inputs.task import TaskDefinition
from coder_eval.schema.records.plan import LineageEntry
from coder_eval.schema.settings import HarnessSettings, Settings, environment_names
from coder_eval_antigravity.settings import AntigravitySettings


def every_settings_model() -> list[type[Settings | HarnessSettings]]:
    """Core ``Settings`` and every registered kind's own settings model: every class that reads the environment."""
    return [Settings, *settings_models().values()]


AMBIENT_SETTINGS_VARS = (
    "PLUGIN_PATH",
    *sorted(
        {
            name
            for model in every_settings_model()
            for field, info in model.model_fields.items()
            for name in environment_names(field, info)
        }
    ),
)
"""``Settings`` and a plugin's ``HarnessSettings`` are ``BaseSettings``: a field a test does not
name is read from the process environment. Left alone, a developer's own ``API_BACKEND`` would change what these tests
resolve, so the frozen snapshot would fail for reasons outside the code.

DERIVED, never hand-listed. A hand list goes stale in silence: an exported ``GEMINI_API_KEY``
was what let the antigravity corpus tasks pass `preflight` on one machine while every machine
without it — CI included — refused them. ``PLUGIN_PATH`` is the one name outside `Settings`,
read by `load_experiments`. `test_hermetic_settings.py` pins the derivation."""

KEYED_HARNESS_SETTINGS = {"antigravity": AntigravitySettings(gemini_api_key="test-gemini", antigravity_model=None)}
"""The plugin settings a corpus compile passes, so `preflight` accepts the antigravity tasks on any machine."""


def clear_ambient_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset every name :data:`AMBIENT_SETTINGS_VARS` holds, so `Settings()` reads its defaults."""
    for name in AMBIENT_SETTINGS_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _hermetic_settings_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear every environment variable ``Settings`` reads, for every test in this package."""
    clear_ambient_settings(monkeypatch)


REPO = Path(__file__).resolve().parents[3]


def write_task_yaml(path: Path, task_id: str, agent: dict[str, Any] | None = None, **extras: Any) -> Path:
    """Write a minimal task YAML into ``path`` and return the file."""
    data: dict[str, Any] = {
        "task_id": task_id,
        "description": f"Test task {task_id}",
        "initial_prompt": "Do something",
        "sandbox": {"driver": "tempdir"},
        "success_criteria": [{"type": "file_exists", "path": "test.py", "description": "File exists"}],
    }
    if agent:
        data["agent"] = agent
    data.update(extras)
    task_file = path / f"{task_id}.yaml"
    task_file.write_text(yaml.dump(data), encoding="utf-8")
    return task_file


def base_task_dict() -> dict[str, Any]:
    """The dataset suite task the fan-out tests substitute rows into."""
    return {
        "task_id": "suite",
        "description": "Suite",
        "initial_prompt": "Prompt: ${row.prompt}",
        "sandbox": {"driver": "tempdir"},
        "success_criteria": [
            {
                "type": "file_contains",
                "path": "out.txt",
                "includes": ["${row.expected}"],
                "description": "Output matches ${row.expected}",
            }
        ],
    }


def make_task_with_dataset(**dataset_kwargs: Any) -> TaskDefinition:
    """:func:`base_task_dict` carrying a ``dataset:`` block built from the keywords."""
    data = base_task_dict()
    data["dataset"] = dataset_kwargs
    return TaskDefinition(**data)


def plugin_root(base: Path, *skills: str, name: str = "coder-eval") -> Path:
    """Build a manifest plugin root holding one ``skills/<name>/SKILL.md`` per name."""
    root = base / name
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    for skill in skills:
        skill_dir = root / "skills" / skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: The {skill} skill.\n---\n\n# {skill}\n", encoding="utf-8"
        )
    return root


def default_experiment(**by_type: dict[str, Any]) -> ExperimentDefinition:
    """The default experiment, optionally carrying one ``by_type`` entry per kind."""
    agent: dict[str, Any] = {"type": "claude-code", "plugins": None}
    if by_type:
        agent["by_type"] = by_type
    return ExperimentDefinition(
        experiment_id="default",
        defaults=ExperimentDefaults(agent=agent),
        variants=[ExperimentVariant(variant_id="default")],
    )


def bare_task(**agent: Any) -> TaskDefinition:
    """A task carrying only the agent fields given, or no agent block at all."""
    return TaskDefinition(
        task_id="t",
        description="d",
        initial_prompt="do it",
        agent=agent or None,
        success_criteria=[{"type": "file_exists", "description": "c", "path": "out.txt"}],
    )


def resolve_through_five_layers(
    default: ExperimentDefinition,
    task: TaskDefinition,
    experiment: ExperimentDefinition | None = None,
    **options: Any,
) -> tuple[TaskDefinition, dict[str, LineageEntry]]:
    """Layers 1-4 then layer 5, the way ``compile_plan`` runs them.

    Layer 5 matters here: ``--type`` only selects a ``by_type`` entry once it has been applied.
    """
    experiment = experiment or ExperimentDefinition(experiment_id="exp", variants=[ExperimentVariant(variant_id="v")])
    plan_options = PlanOptions(**options)
    resolved, lineage, _ = resolve_task_for_variant(default, task, experiment, experiment.variants[0], plan_options)
    apply_cli_overrides(resolved, plan_options, lineage)
    return resolved, lineage
