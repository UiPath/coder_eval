"""``quick_paths``: the unit-test paths ``make quick`` runs for the changed repository paths."""

from pathlib import Path

import pytest

from tools.changed_tests import main, quick_paths


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for directory in (
        "tests/unit/pipeline",
        "tests/contract/pipeline",
        "tests/unit/schema",
        "tests/unit/tools",
        "tests/unit/adapter",
        "harnesses/coder_eval_pi/tests",
        "vendors/uipath/tests",
    ):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "tests/unit/schema/test_task.py").touch()
    return tmp_path


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ("src/coder_eval/pipeline/execute.py", ["tests/contract/pipeline", "tests/unit/pipeline"]),
        ("src/coder_eval/schema/task.py", ["tests/unit/schema"]),
        ("harnesses/coder_eval_pi/coder_eval_pi/decoder.py", ["harnesses/coder_eval_pi/tests"]),
        ("vendors/uipath/coder_eval_uipath/x.py", ["vendors/uipath/tests"]),
        ("tools/set_version.py", ["tests/unit/tools"]),
        ("src/coder_eval_adapter/run.py", ["tests/unit/adapter"]),
        ("tests/unit/schema/test_task.py", ["tests/unit/schema/test_task.py"]),
        ("tests/unit/schema/conftest.py", ["tests/unit/schema"]),
    ],
)
def test_a_changed_path_maps_to_its_tests(repo: Path, changed: str, expected: list[str]) -> None:
    assert quick_paths([changed], repo) == expected


@pytest.mark.parametrize(
    "changed",
    ["src/coder_eval/spi.py", "src/coder_eval/harness/x.py", "docs/USER_GUIDE.md", "Makefile", "tests/README.md", ""],
)
def test_a_path_without_existing_tests_adds_nothing(repo: Path, changed: str) -> None:
    assert quick_paths([changed], repo) == []


def test_a_file_under_a_listed_directory_is_dropped(repo: Path) -> None:
    changed = ["tests/unit/schema/test_task.py", "src/coder_eval/schema/task.py", "src/coder_eval/schema/run.py"]
    assert quick_paths(changed, repo) == ["tests/unit/schema"]


def test_main_prints_one_path_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["tools/changed_tests.py", "Makefile"]) == 0
    assert capsys.readouterr().out == "tests/unit/tools\n"
