"""The root callback: a bad setting in the environment stops every command with exit 2 and one line,
and an installed 0.12 plugin is named in one WARNING that the configured logging writes."""

from __future__ import annotations

import functools
import importlib.metadata
import re
from collections.abc import Iterable

import pytest
from typer.testing import CliRunner

from coder_eval.cli import app
from coder_eval.kernel.entry_points import LEGACY_PLUGIN_GROUP, warn_legacy_plugin_group
from coder_eval.schema.settings import REMOVED_DEFAULT_KNOBS


runner = CliRunner()

BAD_SETTINGS = [
    *((name, "5") for name in REMOVED_DEFAULT_KNOBS),
    ("API_BACKEND", "bogus"),
    ("LOG_LEVEL", "bogus"),
    ("CODER_EVAL_NO_CLAUDE_MOUNT", "bogus"),
]


@pytest.mark.parametrize("argv", [["plan"], ["run", "--help"]], ids=" ".join)
@pytest.mark.parametrize(("name", "value"), BAD_SETTINGS, ids=[name for name, _ in BAD_SETTINGS])
def test_a_bad_setting_exits_2_with_one_line_that_names_it(
    name: str, value: str, argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, value)
    result = runner.invoke(app, argv)
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert result.exit_code == 2, result.output
    assert len(lines) == 1, result.stderr
    assert name in lines[0]
    assert "Traceback" not in result.output


def test_the_version_flag_exits_0_with_a_bad_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_BACKEND", "bogus")
    assert runner.invoke(app, ["--version"]).exit_code == 0
    assert runner.invoke(app, ["--help"]).exit_code == 0


def test_a_lower_case_log_level_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "info")
    assert runner.invoke(app, ["run", "--help"]).exit_code == 0


def test_a_bad_log_level_line_starts_with_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "bogus")
    assert runner.invoke(app, ["plan"]).stderr.startswith("LOG_LEVEL: ")


def test_a_legacy_plugin_is_named_in_one_configured_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    old = importlib.metadata.EntryPoint(name="uipath", value="old_plugin:register", group=LEGACY_PLUGIN_GROUP)

    def discover(*, group: str) -> Iterable[importlib.metadata.EntryPoint]:
        return [old] if group == LEGACY_PLUGIN_GROUP else []

    warn = functools.partial(warn_legacy_plugin_group, entry_points=discover)
    monkeypatch.setattr("coder_eval.cli.warn_legacy_plugin_group", warn)
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    result = runner.invoke(app, ["plan", "--help"])
    assert result.exit_code == 0, result.output
    warnings = [line for line in result.stderr.splitlines() if "WARNING" in line]
    assert len(warnings) == 1, result.stderr
    assert re.fullmatch(r"\d\d:\d\d:\d\d \[WARNING\] kernel\.entry_points: .*", warnings[0]), warnings[0]
    assert "uipath = old_plugin:register" in warnings[0]
