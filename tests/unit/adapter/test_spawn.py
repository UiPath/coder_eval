"""What the host and the adapter process share to start and end a program on either OS."""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath

import pytest

from coder_eval_adapter import spawn


def test_taskkill_is_named_by_absolute_path_under_the_system_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SYSTEMROOT", r"D:\Win")
    argv = spawn.taskkill_argv(42)
    assert argv[0] == r"D:\Win\System32\taskkill.exe"
    assert PureWindowsPath(argv[0]).is_absolute()
    assert argv[1:] == ["/T", "/F", "/PID", "42"]


def test_taskkill_falls_back_to_the_default_system_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SYSTEMROOT", raising=False)
    assert spawn.taskkill_argv(7)[0] == r"C:\Windows\System32\taskkill.exe"


def _program(directory: Path, name: str) -> Path:
    """An empty executable file ``name`` in ``directory``."""
    program = directory / name
    program.write_text("", encoding="utf-8")
    program.chmod(0o755)
    return program


class TestWindowsArgv:
    def test_a_program_on_the_given_path_only_comes_back_absolute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("PATH", str(tmp_path / "elsewhere"))
        program = _program(tmp_path, "tool.exe" if os.name == "nt" else "tool")
        found, *rest = spawn.windows_argv(["tool", "x"], str(tmp_path))
        assert (os.path.normcase(found), rest) == (os.path.normcase(program), ["x"])

    def test_a_program_found_nowhere_comes_back_unchanged(self, tmp_path: Path) -> None:
        assert spawn.windows_argv(["no-such-tool", "x"], str(tmp_path)) == ["no-such-tool", "x"]

    def test_a_batch_file_with_safe_arguments_comes_back_resolved(self, tmp_path: Path) -> None:
        batch = _program(tmp_path, "tool.cmd")
        safe = ["run", "a prompt with spaces", "{x:1}", "C:/a b/c", ""]
        assert spawn.windows_argv(["tool.cmd", *safe], str(tmp_path)) == [str(batch), *safe]

    @pytest.mark.parametrize("character", sorted(spawn.CMD_METACHARACTERS))
    def test_a_batch_file_refuses_a_metacharacter_in_any_argument(self, tmp_path: Path, character: str) -> None:
        _program(tmp_path, "tool.cmd")
        with pytest.raises(OSError, match=r"argument 2 holds a cmd\.exe metacharacter"):
            spawn.windows_argv(["tool.cmd", "safe", f"a{character}b"], str(tmp_path))

    @pytest.mark.parametrize("name", ["tool.cmd", "tool.cmd.", "tool.bat .", "TOOL.CMD"])
    def test_a_batch_name_found_nowhere_is_still_checked(self, tmp_path: Path, name: str) -> None:
        """`CreateProcess` searches places of its own and drops trailing dots and spaces (CVE-2024-43402)."""
        with pytest.raises(OSError, match="is a batch file"):
            spawn.windows_argv([name, "a&b"], str(tmp_path))

    def test_a_batch_file_whose_own_path_holds_a_metacharacter_is_refused(self, tmp_path: Path) -> None:
        """`list2cmdline` quotes only an argument with a space, so ``cmd.exe`` would act on the ``&``."""
        home = tmp_path / "R&D"
        home.mkdir()
        _program(home, "tool.cmd")
        with pytest.raises(OSError, match=r"argument 0 holds a cmd\.exe metacharacter"):
            spawn.windows_argv(["tool.cmd", "safe"], str(home))

    def test_an_upper_case_suffix_is_a_batch_file_too(self, tmp_path: Path) -> None:
        _program(tmp_path, "tool.BAT")
        with pytest.raises(OSError, match="is a batch file"):
            spawn.windows_argv(["tool.BAT", '{"json": 1}'], str(tmp_path))


class TestWindowsEnviron:
    def test_a_missing_system_root_is_added_from_this_process(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
        assert spawn.windows_environ({"PATH": "x"}) == {"PATH": "x", "SYSTEMROOT": r"C:\Windows"}

    @pytest.mark.parametrize("name", ["SystemRoot", "SYSTEMROOT", "systemroot"])
    def test_a_system_root_in_any_letter_case_is_kept(self, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
        monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
        assert spawn.windows_environ({"PATH": "x", name: r"D:\Win"}) == {"PATH": "x", name: r"D:\Win"}

    def test_a_host_without_a_system_root_adds_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("SYSTEMROOT", raising=False)
        assert spawn.windows_environ({"PATH": "x"}) == {"PATH": "x"}

    def test_the_input_is_never_mutated(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
        env = {"PATH": "x"}
        result = spawn.windows_environ(env)
        assert env == {"PATH": "x"}
        assert result is not env
