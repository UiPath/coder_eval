"""Every corpus task passes ``load_task``, which resolves every path its YAML names.

``tests/unit/schema/test_corpus_validates.py`` deliberately stops at the model; this goes one
step further, so a task whose ``dockerfile_path`` is missing, whose ``template_dir`` does not
resolve, or whose ``$PLUGIN_PATH`` is undefined fails here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.resolve.load import load_task
from tests.corpus import own_task_files
from tests.unit.resolve.conftest import REPO


def _corpus_task_files() -> list[Path]:
    return sorted(own_task_files())


def test_the_corpus_is_not_empty() -> None:
    """A glob that silently matched nothing would make every case below vacuous."""
    assert len(_corpus_task_files()) >= 58


@pytest.mark.parametrize("task_file", _corpus_task_files(), ids=lambda p: p.relative_to(REPO).as_posix())
def test_every_corpus_task_loads(task_file: Path, tmp_path: Path) -> None:
    loaded = load_task(task_file, environ={"PLUGIN_PATH": str(tmp_path)})
    assert loaded.task.task_id
    assert loaded.source_yaml
