"""The launcher's testable steps: the `prctl` refusal, the argv and the adapter file loaded by path."""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

import coder_eval_adapter
from coder_eval_adapter import base, run


@pytest.fixture(autouse=True)
def _forget_the_loaded_adapter() -> Iterator[None]:
    yield
    sys.modules.pop(run.MODULE_NAME, None)


def test_a_failing_prctl_refuses_to_run_with_one_stderr_line(capfd: pytest.CaptureFixture[str]) -> None:
    calls: list[tuple[int, ...]] = []

    def prctl(*args: int) -> int:
        calls.append(args)
        return -1

    with pytest.raises(SystemExit) as raised:
        run.refuse_unless_undumpable(prctl)
    assert raised.value.code == 1
    assert calls == [(run.PR_SET_DUMPABLE, 0, 0, 0, 0)]
    assert capfd.readouterr().err == "coder-eval-adapter: prctl(PR_SET_DUMPABLE, 0) failed; refusing to run\n"


def test_a_prctl_that_succeeds_lets_it_run() -> None:
    run.refuse_unless_undumpable(lambda *args: 0)


def test_the_argv_names_the_adapter_file_and_the_kit() -> None:
    assert run.parse(["/a/adapter.py", "--kit", "/kit"]) == (Path("/a/adapter.py"), "/kit")


@pytest.mark.parametrize(
    "argv", [[], ["/a/adapter.py"], ["/a/adapter.py", "--site", "/kit"]], ids=["none", "no-kit", "wrong-flag"]
)
def test_a_bad_argv_exits_with_the_usage(argv: list[str]) -> None:
    with pytest.raises(SystemExit, match=re.escape(run.USAGE)):
        run.parse(argv)


def test_the_package_and_the_kit_go_after_the_standard_library() -> None:
    package_parent = str(Path(coder_eval_adapter.__file__).resolve().parents[1])
    assert run.search_path(["/stdlib.zip", "/stdlib"], "/kit") == ["/stdlib.zip", "/stdlib", package_parent, "/kit"]


def test_an_adapter_file_is_loaded_by_path(tmp_path: Path) -> None:
    path = tmp_path / "adapter.py"
    path.write_text(
        "from coder_eval_adapter import base\n\n"
        "class Mine(base.Adapter):\n"
        "    async def run_turn(self, turn):\n"
        "        return None\n\n"
        "ADAPTER = Mine\n",
        encoding="utf-8",
    )
    loaded = run.load_adapter(path)
    assert issubclass(loaded, base.Adapter)
    assert loaded.__module__ == run.MODULE_NAME


@pytest.mark.parametrize(
    "source", ["X = 1\n", "ADAPTER = 1\n", "ADAPTER = dict\n"], ids=["absent", "not-a-class", "not-an-adapter"]
)
def test_an_adapter_file_without_an_adapter_class_is_refused(tmp_path: Path, source: str) -> None:
    path = tmp_path / "adapter.py"
    path.write_text(source, encoding="utf-8")
    with pytest.raises(TypeError, match="has no ADAPTER that is an Adapter subclass"):
        run.load_adapter(path)


def test_a_file_that_cannot_be_loaded_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ImportError, match="cannot load the adapter file"):
        run.load_adapter(tmp_path / "adapter.txt")
