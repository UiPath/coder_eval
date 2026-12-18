"""The CLI surface (every command's option flags and argument names) against ``snapshots/cli_surface.json``.

Regenerate with ``UPDATE_SNAPSHOTS=1 uv run pytest tests/unit/cli/test_help_snapshot.py -n 0`` and
review the diff. Help prose, defaults and types are not compared (arch#cli).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import typer.main
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.cli.options import removed_option_callback
from coder_eval.testing.goldens import REGENERATE, regenerating
from tests.corpus import changelog_0200


SNAPSHOT = Path(__file__).parent / "snapshots" / "cli_surface.json"
SURFACE_0127 = Path(__file__).parent / "snapshots" / "cli_surface_0127.json"
"""The 0.12.7 surface, frozen: each of its options is accepted with its meaning or refused with its replacement."""
REMOVED_COMMANDS = ("_run-task-internal",)
"""0.12.7 commands that 0.20 does not keep; the 0.20.0 section of the CHANGELOG names each."""
REFUSAL = removed_option_callback("").__qualname__
"""The name of the callback that refuses a removed 0.12.7 option; typer keeps it on the wrapper it adds."""


def surface() -> dict[str, dict[str, list[str]]]:
    """Every command's sorted option flags and argument names, keyed as ``run`` or ``harbor reward``."""
    commands: dict[str, dict[str, list[str]]] = {}

    def visit(command: Any, path: tuple[str, ...]) -> None:
        flags = {flag for p in command.params if p.param_type_name == "option" for flag in (*p.opts, *p.secondary_opts)}
        commands[" ".join(path) or "root"] = {
            "options": sorted(flags - {"--help"}),
            "arguments": sorted(p.name for p in command.params if p.param_type_name == "argument" and p.name),
        }
        for name, sub in getattr(command, "commands", {}).items():
            visit(sub, (*path, name))

    visit(typer.main.get_command(app), ())
    return commands


def test_the_cli_surface_matches_its_snapshot() -> None:
    actual = json.dumps(surface(), indent=2, sort_keys=True) + "\n"
    if regenerating():
        SNAPSHOT.write_text(actual, encoding="utf-8")
    assert SNAPSHOT.exists(), (
        f"{SNAPSHOT.name} is missing; run `{REGENERATE}=1 uv run pytest tests/unit/cli/test_help_snapshot.py -n 0`"
    )
    assert SNAPSHOT.read_text(encoding="utf-8") == actual


@pytest.mark.parametrize("command", sorted(surface()))
def test_no_help_screen_prints_a_click_paragraph_marker(command: str) -> None:
    argv = [] if command == "root" else command.split()
    result = CliRunner().invoke(app, [*argv, "--help"])
    assert result.exit_code == 0, result.output
    assert "\\b" not in result.output


def lost_0127_flags(current: dict[str, dict[str, list[str]]], old: dict[str, dict[str, list[str]]]) -> list[str]:
    """Each 0.12.7 command, or ``command option``, that ``current`` lacks, but for `REMOVED_COMMANDS`."""
    lost: list[str] = []
    for command, old_surface in old.items():
        if command in REMOVED_COMMANDS:
            continue
        if command not in current:
            lost.append(command)
            continue
        lost.extend(f"{command} {flag}" for flag in old_surface["options"] if flag not in current[command]["options"])
    return lost


def test_every_0127_option_is_still_on_its_command() -> None:
    old = json.loads(SURFACE_0127.read_text(encoding="utf-8"))
    assert lost_0127_flags(surface(), old) == []


def test_the_comparison_notices_a_lost_option() -> None:
    old = json.loads(SURFACE_0127.read_text(encoding="utf-8"))
    current = surface()
    current["report"] = {**current["report"], "options": [f for f in current["report"]["options"] if f != "--rebuild"]}
    assert lost_0127_flags(current, old) == ["report --rebuild"]


def refused_flags() -> list[str]:
    """Each hidden option flag that a command refuses through `removed_option_callback`."""
    flags: set[str] = set()

    def visit(command: Any) -> None:
        for param in command.params:
            if getattr(param, "hidden", False) and getattr(param.callback, "__qualname__", None) == REFUSAL:
                flags.update(param.opts)
        for sub in getattr(command, "commands", {}).values():
            visit(sub)

    visit(typer.main.get_command(app))
    return sorted(flags)


def test_each_removed_command_is_in_the_changelog() -> None:
    section = changelog_0200()
    old = json.loads(SURFACE_0127.read_text(encoding="utf-8"))
    for command in REMOVED_COMMANDS:
        assert command in old
        assert command in section, f"the 0.20.0 section of CHANGELOG.md does not name {command}"


def test_each_refused_option_is_in_the_changelog() -> None:
    section = changelog_0200()
    flags = refused_flags()
    assert flags
    unnamed = [flag for flag in flags if flag not in section]
    assert unnamed == [], f"the 0.20.0 section of CHANGELOG.md does not name {unnamed}"
