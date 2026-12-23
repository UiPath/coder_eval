"""The ``$REFERENCE_DIR`` token rules, the refused ``$TASK_DIR`` token, and the reserved container directories."""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.schema.inputs.container_paths import (
    CONTAINER_FRAMEWORK_DIR,
    CONTAINER_GRADER_DIR,
    CONTAINER_REFERENCE_DIR,
    CONTAINER_SCRATCH_DIR,
    CONTAINER_WORK_DIR,
    REFERENCE_DIR_TOKEN,
    RESERVED_CONTAINER_DIRS,
    TASK_DIR_TOKEN,
    command_uses_token,
    is_reserved_container_path,
    path_uses_token,
    require_bare_tokens,
    resolve_host_path,
)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("$TASK_DIR", True),
        ("$TASK_DIR/x", True),
        ("$TASK_DIR\\x", True),
        ("${TASK_DIR}", True),
        ("${TASK_DIR}/x", True),
        ("${TASK_DIRECTORY}/x", False),
        ("$TASK_DIRECTORY", False),
        ("$TASK_DIRECTORY/x", False),
        ("prefix/$TASK_DIR", False),
        ("", False),
        ("$REFERENCE_DIR", False),
    ],
)
def test_path_uses_token(path: str, expected: bool) -> None:
    assert path_uses_token(path, TASK_DIR_TOKEN) is expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('diff -r "$REFERENCE_DIR" out/', True),
        ('diff -r "${REFERENCE_DIR}" out/', True),
        ("echo $REFERENCE_DIR", True),
        ("echo $REFERENCE_DIRECTORY", False),
        ("echo $REFERENCE_DIR_2", False),
        ("echo REFERENCE_DIR", False),
        ("", False),
        ("echo $REFERENCE_DIRECTORY && cat $REFERENCE_DIR", True),
    ],
)
def test_command_uses_token(command: str, expected: bool) -> None:
    assert command_uses_token(command, REFERENCE_DIR_TOKEN) is expected


def test_the_brace_form_of_the_reference_token_is_refused() -> None:
    with pytest.raises(ValueError, match=r"spells \$\{REFERENCE_DIR\}; a path field takes the bare form"):
        require_bare_tokens("${REFERENCE_DIR}/x", "files entry")


def test_the_bare_reference_token_passes() -> None:
    require_bare_tokens("$REFERENCE_DIR/x", "files entry")


def test_a_reference_path_resolves_under_the_reference(tmp_path: Path) -> None:
    assert resolve_host_path("$REFERENCE_DIR/x", tmp_path) == (tmp_path / "x").resolve()
    assert resolve_host_path("$REFERENCE_DIR", tmp_path) == tmp_path.resolve()


def test_a_braced_reference_path_resolves_under_the_reference(tmp_path: Path) -> None:
    assert resolve_host_path("${REFERENCE_DIR}/x", tmp_path) == (tmp_path / "x").resolve()


def test_a_reference_path_with_no_reference_resolves_to_a_missing_path() -> None:
    assert resolve_host_path("$REFERENCE_DIR/x", None) == Path("$REFERENCE_DIR/x")


def test_a_path_with_no_reference_token_is_a_workspace_path(tmp_path: Path) -> None:
    assert resolve_host_path("$TASK_DIR/x", tmp_path) is None
    assert resolve_host_path("out/x.json", tmp_path) is None


def test_the_reserved_set_holds_every_framework_directory() -> None:
    """A working_dir validator reads this set, so a new framework path must join it."""
    assert set(RESERVED_CONTAINER_DIRS) == {
        "/",
        "/work",
        "/opt/coder-eval",
        "/opt/coder-eval/scratch",
        "/opt/coder-eval/grader",
        "/opt/coder-eval/scratch/references",
    }


def test_every_reserved_path_is_absolute_and_distinct() -> None:
    paths = [
        CONTAINER_WORK_DIR,
        CONTAINER_FRAMEWORK_DIR,
        CONTAINER_SCRATCH_DIR,
        CONTAINER_GRADER_DIR,
        CONTAINER_REFERENCE_DIR,
    ]
    assert all(path.startswith("/") for path in paths)
    assert len(set(paths)) == len(paths)


def test_the_staged_material_lives_outside_the_workspace() -> None:
    """arch#rule-grading-material-never: nothing the framework stages may sit where the agent's own files are."""
    for path in (CONTAINER_SCRATCH_DIR, CONTAINER_GRADER_DIR, CONTAINER_REFERENCE_DIR):
        assert not path.startswith(CONTAINER_WORK_DIR + "/")
        assert path != CONTAINER_WORK_DIR


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/", True),
        ("/work", True),
        ("/work/", True),
        ("/work/anything", True),
        ("/opt/coder-eval", True),
        ("/opt/coder-eval/scratch/references/deep", True),
        ("/opt/coder-eval-other", False),
        ("/root", False),
        ("/app", False),
        ("/workspace", False),
    ],
)
def test_is_reserved_container_path(path: str, expected: bool) -> None:
    assert is_reserved_container_path(path) is expected


def test_every_reserved_directory_answers_for_itself_and_its_subtree() -> None:
    """``/`` is the one reserved path with no subtree: every absolute path sits under it."""
    for reserved in RESERVED_CONTAINER_DIRS:
        assert is_reserved_container_path(reserved)
        if reserved != "/":
            assert is_reserved_container_path(f"{reserved}/child")
