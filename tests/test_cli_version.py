"""``coder-eval --version`` prints the package version, and the root registers exactly the expected commands."""

import importlib.metadata
import sys
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from coder_eval import __version__
from coder_eval.cli import app, main


runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_telemetry(monkeypatch: pytest.MonkeyPatch) -> None:
    """The root callback would start the real exporter, which sends events and spools to the temp dir."""
    monkeypatch.setenv("TELEMETRY_ENABLED", "false")


def test_version_prints_the_package_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.strip() == f"coder-eval {__version__}"


def test_version_is_the_installed_distribution_version() -> None:
    """``__version__`` is a literal `make set-version` writes; the installed metadata must agree."""
    assert __version__ == importlib.metadata.version("coder-eval")


def test_help_lists_migrate_only() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "--version" in result.output
    assert "migrate" in result.output.split("Commands")[1]


def test_the_registered_commands_are_the_ones_the_step_has_built() -> None:
    """Every root command and group, by hand."""
    names = [command.name for command in app.registered_commands]
    assert names == ["init", "run", "execute", "plan", "evaluate", "report", "aggregate", "migrate", "export"]
    assert [group.name for group in app.registered_groups] == ["harbor"]


def test_no_arguments_prints_help() -> None:
    result = runner.invoke(app, [])
    assert result.exit_code == 0
    assert "Usage" in result.output


def test_main_runs_the_app(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(sys, "argv", ["coder-eval", "--version"])
    with pytest.raises(SystemExit) as raised:
        main()
    assert raised.value.code == 0
    assert capsys.readouterr().out.strip() == f"coder-eval {__version__}"


def test_the_console_script_runs_main() -> None:
    """`main` flushes telemetry in `finally`; a script that points at `app` skips it."""
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["scripts"]["coder-eval"] == "coder_eval.cli:main"
