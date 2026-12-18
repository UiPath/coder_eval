"""Every corpus task YAML and every experiment YAML validates against the input models.

Validation only: no path is resolved and no file a task points at is opened, which
``tests/unit/resolve/test_corpus_loads.py`` does.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coder_eval.schema.inputs.agent_config import BaseAgentConfig
from coder_eval.schema.inputs.experiment import ExperimentDefinition
from coder_eval.schema.inputs.task import TaskDefinition
from tests.corpus import own_task_files


REPO = Path(__file__).resolve().parents[3]

EXPERIMENT_ROOTS = (REPO / "experiments",)


def _yaml_files(roots: tuple[Path, ...]) -> list[Path]:
    found = {path for root in roots if root.is_dir() for path in root.rglob("*.yaml")}
    return sorted(found)


TASK_FILES = own_task_files()
EXPERIMENT_FILES = _yaml_files(EXPERIMENT_ROOTS)


def _ids(paths: list[Path]) -> list[str]:
    return [path.relative_to(REPO).as_posix() for path in paths]


def _load(path: Path) -> dict[str, object]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{path} is not a mapping"
    return document


def test_the_corpus_is_not_empty() -> None:
    """A glob that silently matches nothing would make every case below vacuous."""
    assert len(TASK_FILES) >= 58
    assert len(EXPERIMENT_FILES) >= 7


@pytest.mark.parametrize("path", TASK_FILES, ids=_ids(TASK_FILES))
def test_a_task_validates(path: Path) -> None:
    TaskDefinition.model_validate(_load(path))


@pytest.mark.parametrize("path", EXPERIMENT_FILES, ids=_ids(EXPERIMENT_FILES))
def test_an_experiment_validates(path: Path) -> None:
    ExperimentDefinition.model_validate(_load(path))


def test_a_task_without_an_agent_type_parses_as_the_base_config() -> None:
    """Four corpus tasks omit `agent.type`; the kind arrives from the experiment or the CLI."""
    untyped = [path for path in TASK_FILES if (_load(path).get("agent") or {}).get("type") is None]
    assert untyped, "expected at least one task that omits agent.type"
    for path in untyped:
        agent = TaskDefinition.model_validate(_load(path)).agent
        assert agent is None or (type(agent) is BaseAgentConfig and agent.type is None), path


def test_every_corpus_task_id_is_unique() -> None:
    ids = [_load(path)["task_id"] for path in TASK_FILES]
    assert len(ids) == len(set(ids)), "duplicate task_id in the corpus"
