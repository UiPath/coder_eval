from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.hermetic import REPO, hermetic_path, place_copy, shell_python, uv_program


posix_links = pytest.mark.skipif(os.name == "nt", reason="the POSIX value is a directory of links; Windows has none")
windows_only = pytest.mark.skipif(os.name != "nt", reason="the Windows value names the interpreter's own directory")


def _tools() -> Path:
    return Path(hermetic_path().split(os.pathsep)[0])


def test_the_path_ends_with_the_default_path() -> None:
    assert hermetic_path().endswith(os.pathsep + os.defpath)


@posix_links
def test_the_first_entry_holds_only_a_python3_that_is_this_interpreter_and_the_hosts_uv() -> None:
    tools = _tools()
    expected = ["python3", "uv"] if shutil.which("uv") else ["python3"]
    assert sorted(entry.name for entry in tools.iterdir()) == expected
    assert (tools / "python3").resolve() == Path(sys.executable).resolve()


@posix_links
def test_without_uv_the_first_entry_holds_only_python3() -> None:
    tools = Path(hermetic_path(uv=False).split(os.pathsep)[0])
    assert [entry.name for entry in tools.iterdir()] == ["python3"]


def test_a_second_call_returns_the_same_path() -> None:
    assert hermetic_path() == hermetic_path()


@posix_links
def test_the_directory_is_under_the_repository_tmp() -> None:
    assert _tools().is_relative_to(REPO / "tmp")


def test_a_placed_copy_has_the_source_name_and_bytes_and_leaves_nothing_else(tmp_path: Path) -> None:
    source = tmp_path / "uv.exe"
    source.write_bytes(b"uv")
    tools = tmp_path / "tools"
    tools.mkdir()
    place_copy(source, tools)
    assert [entry.name for entry in tools.iterdir()] == ["uv.exe"]
    assert (tools / "uv.exe").read_bytes() == b"uv"


def test_a_copy_already_in_place_is_kept(tmp_path: Path) -> None:
    source = tmp_path / "uv.exe"
    source.write_bytes(b"new")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "uv.exe").write_bytes(b"old")
    place_copy(source, tools)
    assert [entry.name for entry in tools.iterdir()] == ["uv.exe"]
    assert (tools / "uv.exe").read_bytes() == b"old"


def test_a_rename_refused_by_a_running_copy_removes_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "uv.exe"
    source.write_bytes(b"uv")
    tools = tmp_path / "tools"
    tools.mkdir()

    def in_use(self: Path, target: Path) -> Path:
        raise PermissionError(target)

    monkeypatch.setattr(Path, "replace", in_use)
    place_copy(source, tools)
    assert list(tools.iterdir()) == []


@windows_only
def test_on_windows_the_interpreters_directory_then_a_copy_of_uv_then_the_default_path() -> None:
    value = hermetic_path()
    assert value.endswith(os.pathsep + os.defpath)
    head = value.removesuffix(os.pathsep + os.defpath).split(os.pathsep)
    assert Path(head[0]) == Path(sys.executable).parent
    host_uv = uv_program()
    if host_uv is None:
        assert len(head) == 1
        return
    (tools,) = head[1:]
    assert Path(tools).is_relative_to(REPO / "tmp")
    assert [entry.name for entry in Path(tools).iterdir()] == [Path(host_uv).name]


@windows_only
def test_on_windows_a_uv_cmd_wrapper_first_on_the_path_is_not_the_uv_that_is_copied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "uv.cmd").write_text("@echo off\r\nexit /b 1\r\n")
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path), os.environ["PATH"]]))
    found = uv_program()
    assert found is None or Path(found).name.lower() == "uv.exe"


@windows_only
def test_on_windows_without_uv_the_path_is_the_interpreters_directory_then_the_default_path() -> None:
    assert hermetic_path(uv=False) == os.pathsep.join([str(Path(sys.executable).parent), os.defpath])


def test_a_shell_python_command_quotes_this_interpreter_and_the_code() -> None:
    assert shell_python("print(1)") == f'"{sys.executable}" -c "print(1)"'


def test_a_shell_python_command_names_the_interpreter_it_is_given() -> None:
    assert shell_python("print(1)", interpreter="python3") == '"python3" -c "print(1)"'


def test_a_shell_python_command_runs_in_the_host_shell(tmp_path: Path) -> None:
    command = shell_python("open('proof.txt','w').write('hello'); print('ran')")
    done = subprocess.run(  # noqa: S602
        command, shell=True, cwd=tmp_path, capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL
    )
    assert done.stdout.strip() == "ran"
    assert (tmp_path / "proof.txt").read_text() == "hello"


@pytest.mark.parametrize("character", ['"', "$", "`", "\\", "%", "!"])
def test_a_shell_python_command_refuses_a_character_a_shell_acts_on(character: str) -> None:
    with pytest.raises(ValueError, match="shell"):
        shell_python(f"print('{character}')")
