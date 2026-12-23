"""The rendered shim: valid, stdlib-only, and it runs where coder-eval is not installed."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from coder_eval.env.recorder import parse_entries, render_shim
from coder_eval.schema.inputs.cli_match import CliMatch, FlagMatch
from coder_eval.schema.inputs.recorded_cli import RECORD_CLI_LOG_NAME, CliResponse, RecordedCli


def _spec(**overrides: object) -> RecordedCli:
    base: dict[str, object] = {"tool": "uip", "exit_code": 0, "stdout": "default out", "stderr": ""}
    return RecordedCli(**(base | overrides))  # type: ignore[arg-type]


def _with_rule() -> RecordedCli:
    """A flag key is the BARE name, not the spelling the agent types."""
    response = CliResponse(when=CliMatch(flags={"json": FlagMatch(present=True)}), exit_code=7, stdout="matched\n")
    return _spec(responses=[response])


def _render(spec: RecordedCli) -> str:
    return render_shim(spec, interpreter=sys.executable)


class TestTheRenderedSource:
    def test_it_is_valid_python_and_embeds_the_configuration(self) -> None:
        rendered = _render(_spec())
        ast.parse(rendered)
        assert "TOOL = 'uip'" in rendered
        assert "STDOUT_TEXT = 'default out'" in rendered

    def test_it_carries_the_matchers_own_source(self) -> None:
        """The same matcher `cli_called` grades with, so a rule and its criterion cannot drift."""
        rendered = _render(_with_rule())
        assert "def select_rule(" in rendered
        assert "class FlagPredicate(TypedDict):" in rendered

    def test_every_import_names_a_standard_library_module(self) -> None:
        """The environment has no coder-eval, so one non-stdlib import makes the shim a crash."""
        tree = ast.parse(_render(_with_rule()))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        assert imported <= sys.stdlib_module_names, sorted(imported - sys.stdlib_module_names)

    def test_it_names_no_sidecar(self) -> None:
        assert "argv_match.py" not in _render(_with_rule())
        assert "importlib" not in _render(_with_rule())

    def test_it_is_pure_ascii(self) -> None:
        """A shim is written into an environment whose filesystem encoding is not ours to assume."""
        _render(_spec(stdout="héllo")).encode("ascii")

    def test_importing_it_executes_nothing(self, tmp_path: Path) -> None:
        """Everything is behind ``__main__``, so a checker that reads the file runs no tool."""
        module = tmp_path / "shim_module.py"
        module.write_text(_render(_spec()), encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-c", f"import runpy; runpy.run_path({str(module)!r}, run_name='not_main')"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        assert done.stdout == ""

    def test_the_shebang_is_absolute_for_a_host_run(self) -> None:
        """`#!/usr/bin/env python3` resolves through the very PATH the recorder dir is prepended
        to, so a `tool: python3` shim with that shebang re-execs itself forever."""
        assert _render(_spec()).splitlines()[0] == f"#!{sys.executable}"


def _run(tmp_path: Path, spec: RecordedCli, *argv: str) -> subprocess.CompletedProcess[str]:
    shim = tmp_path / spec.tool
    shim.write_text(_render(spec), encoding="utf-8")
    shim.chmod(0o755)
    return subprocess.run(
        [sys.executable, "-I", "-S", str(shim), *argv],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def _log(tmp_path: Path) -> list[dict[str, object]]:
    text = (tmp_path / RECORD_CLI_LOG_NAME).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestItRuns:
    def test_it_records_under_an_isolated_interpreter(self, tmp_path: Path) -> None:
        """``-I -S``: no site, no PYTHONPATH, no cwd on sys.path — nothing installed."""
        done = _run(tmp_path, _spec(), "status", "--json")
        assert done.returncode == 0, done.stderr
        assert done.stdout == "default out"
        (entry,) = _log(tmp_path)
        assert entry["argv"] == ["status", "--json"]
        assert entry["tool"] == "uip"

    def test_recorded_at_is_an_iso_stamp_with_milliseconds(self, tmp_path: Path) -> None:
        """The run orders these against `stream.jsonl`, which needs more than whole seconds."""
        _run(tmp_path, _spec(), "status")
        stamp = str(_log(tmp_path)[0]["recorded_at"])
        assert stamp.endswith("Z")
        assert len(stamp) == len("2026-03-02T12:00:00.000Z")

    def test_a_rule_answers_through_the_spliced_matcher(self, tmp_path: Path) -> None:
        done = _run(tmp_path, _with_rule(), "status", "--json")
        assert done.returncode == 7, done.stderr
        assert done.stdout == "matched\n"
        assert _log(tmp_path)[0]["rule"] == 0

    def test_an_unmatched_invocation_takes_the_defaults(self, tmp_path: Path) -> None:
        done = _run(tmp_path, _with_rule(), "status")
        assert done.returncode == 0
        assert "rule" not in _log(tmp_path)[0]

    def test_a_sibling_module_cannot_shadow_the_matchers_imports(self, tmp_path: Path) -> None:
        """The hazard the sidecar's `sys.path` block existed for, now unreachable."""
        (tmp_path / "typing.py").write_text("raise RuntimeError('shadowed')\n", encoding="utf-8")
        (tmp_path / "re.py").write_text("raise RuntimeError('shadowed')\n", encoding="utf-8")
        assert _run(tmp_path, _with_rule(), "status", "--json").returncode == 7

    def test_it_never_reads_stdin(self, tmp_path: Path) -> None:
        """An open pipe must not hang a tool that answers from literals."""
        shim = tmp_path / "uip"
        shim.write_text(_render(_spec()), encoding="utf-8")
        shim.chmod(0o755)
        done = subprocess.run(
            [sys.executable, "-I", "-S", str(shim), "status"],
            stdin=subprocess.PIPE,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        assert done.returncode == 0, done.stderr

    @pytest.mark.parametrize("argument", ["--flag=a b", "ünïcøde", "with\ttab"], ids=["spaces", "unicode", "tab"])
    def test_an_exotic_argument_survives_as_one_entry(self, tmp_path: Path, argument: str) -> None:
        """argv is a LIST: a joined string cannot tell one argument from two."""
        _run(tmp_path, _spec(), argument)
        assert _log(tmp_path)[0]["argv"] == [argument]

    def test_non_ascii_output_survives_the_escaping(self, tmp_path: Path) -> None:
        """The shim source is escaped to ASCII, so prove the escape is reversible.

        An escape that renders but does not round-trip serves the agent mojibake, which reads as
        the tool's own output and is graded as such.
        """
        shim = tmp_path / "uip"
        shim.write_text(_render(_spec(stdout="h\u00e9llo \u2014 \u4e2d\u6587")), encoding="utf-8")
        shim.chmod(0o755)
        done = subprocess.run(
            [sys.executable, "-I", "-S", str(shim), "status"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert done.stdout.decode("utf-8") == "h\u00e9llo \u2014 \u4e2d\u6587"

    def test_every_invocation_appends(self, tmp_path: Path) -> None:
        for _ in range(3):
            _run(tmp_path, _spec(), "status")
        assert len(_log(tmp_path)) == 3


class TestParseEntries:
    def test_it_pairs_argv_with_the_whole_record(self) -> None:
        usable, unusable = parse_entries(['{"argv": ["a"], "tool": "uip"}'])
        assert usable == [(["a"], {"argv": ["a"], "tool": "uip"})]
        assert unusable == 0

    @pytest.mark.parametrize(
        "line",
        ["not json", "[1, 2]", '{"argv": "a string"}', '{"argv": [1]}', '{"no": "argv"}', "[" * 100_000, "null"],
        ids=[
            "unparseable",
            "not-an-object",
            "argv-not-a-list",
            "argv-not-strings",
            "argv-absent",
            "nested-past-the-parsers-depth",
            "json-null",
        ],
    )
    def test_an_unreadable_record_is_counted_not_dropped(self, line: str) -> None:
        """It might be the very call a negative guard forbids."""
        usable, unusable = parse_entries([line])
        assert usable == []
        assert unusable == 1

    def test_blank_lines_are_neither(self) -> None:
        assert parse_entries(["", "   ", "\n"]) == ([], 0)
