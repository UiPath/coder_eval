"""`authored_path`: one `$VAR` path expanded and made absolute, with one message per failure.

The plugin wording is the 0.12.7 wording; a message never names a value a variable expanded to.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.resolve.paths import AuthoredPathError, authored_path
from coder_eval.schema.inputs.credentials import WITHHELD


def _refusal(raw: str, **kwargs: object) -> str:
    with pytest.raises(AuthoredPathError) as refused:
        authored_path(raw, **kwargs)  # type: ignore[arg-type]
    return str(refused.value)


def test_an_undefined_variable_without_a_kind_names_it(tmp_path: Path) -> None:
    message = _refusal("$TEMPLATES/a", base=tmp_path, environ={}, field="sandbox.template_sources path", must_be=None)
    assert message == (
        "sandbox.template_sources path '$TEMPLATES/a' references undefined environment variable(s): $TEMPLATES. "
        "Set them before loading the task (e.g. in .env)."
    )


def test_an_undefined_variable_for_a_directory_is_the_parity_text(tmp_path: Path) -> None:
    message = _refusal("$PLUGIN_PATH", base=None, environ={}, field="agent.plugins path", must_be="directory")
    assert message == (
        "agent.plugins path '$PLUGIN_PATH' resolved to '$PLUGIN_PATH', which is not a directory (env var likely unset)"
    )


def test_a_missing_relative_file_names_its_absolute_path(tmp_path: Path) -> None:
    message = _refusal("Dockerfile", base=tmp_path, environ={}, field="sandbox.docker.dockerfile_path", must_be="file")
    assert message == (
        f"sandbox.docker.dockerfile_path 'Dockerfile' resolved to {str(tmp_path / 'Dockerfile')!r}, "
        "which is not a file (path does not exist)"
    )


def test_an_expanded_value_is_withheld(tmp_path: Path) -> None:
    value = "x-secret-value"
    message = _refusal(
        "$SECRETDIR/plugin", base=None, environ={"SECRETDIR": value}, field="agent.plugins path", must_be="directory"
    )
    assert message == f"agent.plugins path '$SECRETDIR/plugin' is not a directory after expanding $SECRETDIR {WITHHELD}"
    assert value not in message


def test_a_relative_path_resolves_against_the_base(tmp_path: Path) -> None:
    (tmp_path / "templates").mkdir()
    resolved = authored_path("templates", base=tmp_path, environ={}, field="f", must_be="directory")
    assert resolved == (tmp_path / "templates").resolve()


def test_without_a_base_a_relative_path_resolves_against_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "plugin").mkdir()
    monkeypatch.chdir(tmp_path)
    assert (
        authored_path("plugin", base=None, environ={}, field="f", must_be="directory")
        == (tmp_path / "plugin").resolve()
    )


def test_a_defined_variable_expands(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    resolved = authored_path("$ROOT/Dockerfile", base=None, environ={"ROOT": str(tmp_path)}, field="f", must_be="file")
    assert resolved == (tmp_path / "Dockerfile").resolve()


def test_a_dataset_reference_is_left_alone(tmp_path: Path) -> None:
    resolved = authored_path("${row.template}", base=tmp_path, environ={}, field="f", must_be=None)
    assert resolved == (tmp_path / "${row.template}").resolve()


def test_an_unreadable_path_is_refused_without_naming_the_expanded_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A permission error names the path it could not stat, which holds the expanded value."""
    value = "x-secret-value"

    def denied(self: Path) -> bool:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "is_dir", denied)
    message = _refusal(
        "$SECRETDIR/plugin", base=None, environ={"SECRETDIR": value}, field="agent.plugins path", must_be="directory"
    )
    assert value not in message


def test_an_absolute_path_is_kept_as_written_when_a_base_is_given(tmp_path: Path) -> None:
    """Only a relative path resolves against ``base``; an absolute one keeps its links."""
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    assert authored_path(str(link), base=tmp_path / "elsewhere", environ={}, field="f", must_be="directory") == link
    assert authored_path(str(link), base=None, environ={}, field="f", must_be="directory") == target.resolve()
