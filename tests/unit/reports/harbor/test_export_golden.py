"""The whole exported tree of one canonical task, byte for byte, against a committed snapshot.

A transpiler drifts in plausible ways (a field maps to the wrong TOML key, a template loses a
line) that no unit case probes; the diff over every file catches that.
``fixtures/export_golden/source_task/`` is the 0.12.7 source task, unchanged. The expected tree
differs from the 0.12.7 tree as arch#harbor records.

Regenerate after an intentional change with ``UPDATE_SNAPSHOTS=1 uv run pytest <this file>`` and
read the diff before committing.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coder_eval import __version__
from coder_eval.pipeline.compile import compile_tasks
from coder_eval.reports.harbor.packager import render_export
from coder_eval.reports.harbor.write import write_tree
from coder_eval.schema.settings import Settings
from coder_eval.testing.goldens import regenerating
from tests.unit.reports.harbor.conftest import export_options


VERSION_MARK = "<VERSION>"
"""The golden names the running version by this mark, so a release bump does not rewrite it."""

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "export_golden"
SOURCE_TASK = FIXTURE_ROOT / "source_task" / "task.yaml"
EXPECTED_DIR = FIXTURE_ROOT / "expected"


def relative_files(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_export_matches_the_committed_golden_tree(tmp_path: Path) -> None:
    plan = compile_tasks(
        [SOURCE_TASK],
        experiment=None,
        options=export_options(),
        settings=Settings(runs_dir=tmp_path / "runs"),
    )
    regen = regenerating()
    out_dir = EXPECTED_DIR if regen else tmp_path / "out"
    write_tree(render_export(plan.tasks[0], version=__version__, environ={}), out_dir)
    if regen:
        for path in (p for p in EXPECTED_DIR.rglob("*") if p.is_file()):
            path.write_text(path.read_text(encoding="utf-8").replace(__version__, VERSION_MARK), encoding="utf-8")
        return
    actual = {name: text.replace(__version__, VERSION_MARK) for name, text in relative_files(out_dir).items()}
    expected = relative_files(EXPECTED_DIR)
    assert set(actual) == set(expected), (
        f"only in export: {sorted(set(actual) - set(expected))}; only in golden: {sorted(set(expected) - set(actual))}"
    )
    for rel_path, text in expected.items():
        assert actual[rel_path] == text, f"content drifted for {rel_path}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX-only: NTFS has no chmod executable bit")
def test_test_sh_is_executable_in_the_golden_tree() -> None:
    test_sh = EXPECTED_DIR / "tests" / "test.sh"
    assert test_sh.is_file()
    assert test_sh.stat().st_mode & 0o111
