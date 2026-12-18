"""Which task YAMLs a command was given, or the ones it discovers under ``tasks/``.

Discovery is a source-checkout feature: the corpus is not shipped in the wheel.
"""

from __future__ import annotations

from pathlib import Path

import typer

from coder_eval.resolve.load import repo_root


def default_tasks_dir() -> Path:
    """The corpus directory zero-argument discovery reads."""
    return repo_root() / "tasks"


def _yaml_files_under(directory: Path) -> list[Path]:
    """Every ``.yaml`` under ``directory``, sorted."""
    return sorted(directory.rglob("*.yaml"))


def discover_default_tasks() -> list[Path]:
    """Every ``.yaml`` under ``tasks/``, sorted.

    Sorted, not shuffled: the plan's output is a frozen snapshot, so its order must be stable.

    Raises:
        typer.Exit: the directory is absent or holds no YAML file.
    """
    tasks_dir = default_tasks_dir()
    if not tasks_dir.is_dir():
        typer.echo(f"Default tasks directory not found: {tasks_dir}", err=True)
        typer.echo(
            "Hint: zero-argument task discovery needs a source checkout. "
            + "Give explicit task file paths instead: coder-eval plan task1.yaml task2.yaml",
            err=True,
        )
        raise typer.Exit(1)

    task_files = _yaml_files_under(tasks_dir)
    if not task_files:
        typer.echo(f"No .yaml files found in {tasks_dir}", err=True)
        raise typer.Exit(1)
    return task_files


def expand_task_files(task_files: list[Path]) -> list[Path]:
    """Expand each argument as a file, a directory or a glob, sorted and de-duplicated.

    Every pattern is checked on its own: one stale entry among several used to run the
    surviving subset and exit 0, so a CI gate reported green over tasks it never measured. A
    directory expands to the YAML files under it for the same reason — matching the directory
    itself would plan nothing and still exit 0.

    Raises:
        typer.Exit: a pattern matches nothing, or nothing matches at all.
    """
    matched: list[Path] = []
    unmatched: list[Path] = []
    for pattern in task_files:
        if pattern.is_file():
            matched.append(pattern)
            continue
        if pattern.is_dir():
            found = _yaml_files_under(pattern)
            if not found:
                unmatched.append(pattern)
            matched.extend(found)
            continue
        if pattern.is_absolute():
            matches = list(Path(pattern.anchor).glob(str(pattern.relative_to(pattern.anchor))))
        else:
            matches = list(Path().glob(str(pattern)))
        matches = [m for m in matches if m.is_file()]
        if not matches:
            unmatched.append(pattern)
        matched.extend(matches)

    # The union check stands on its own: an empty argument list reaches here with nothing
    # unmatched, and returning [] would run a zero-task suite green.
    if unmatched or not matched:
        typer.echo("No task files found!", err=True)
        for pattern in unmatched:
            typer.echo(f"  no match: {pattern}", err=True)
        raise typer.Exit(1)

    return sorted(dict.fromkeys(matched))


def task_files_or_default(task_files: list[Path] | None) -> list[Path]:
    """The given task files expanded by `expand_task_files`, or, when none is given, the corpus.

    Raises:
        typer.Exit: as `expand_task_files` or `discover_default_tasks` does.
    """
    return expand_task_files(task_files) if task_files else discover_default_tasks()
