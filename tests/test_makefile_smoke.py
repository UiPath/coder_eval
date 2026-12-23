"""The Makefile's contracts: the smoke globs, the worker cap and the commit-message script.

``make test-smoke``'s globs cover every smoke-tagged task in the corpus. When the globs and the
tags drift, ``make test-smoke`` silently skips a task it claims to gate. No target starts one
worker per core, and ``tools/check_commit_msg.sh`` is the one list of commit types.
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from tests.corpus import own_task_files
from tests.makefile import recipe


REPO = Path(__file__).resolve().parent.parent
_SMOKE_GLOBS = re.compile(r"^SMOKE_GLOBS\s*:=\s*(?P<globs>.+)$", re.MULTILINE)
_SMOKE_TAG = re.compile(r"\bsmoke-(?:pass|fail|variants)\b")


def _expanded() -> set[Path]:
    match = _SMOKE_GLOBS.search((REPO / "Makefile").read_text(encoding="utf-8"))
    assert match, "the Makefile defines SMOKE_GLOBS"
    return {path for glob in match.group("globs").split() for path in REPO.glob(glob)}


def _tagged() -> set[Path]:
    corpus = (path for path in own_task_files() if "samples" not in path.parts)
    return {path for path in corpus if _SMOKE_TAG.search(path.read_text(encoding="utf-8"))}


def test_the_globs_expand_to_tasks() -> None:
    assert _expanded()


def test_every_smoke_tagged_task_is_inside_the_globs() -> None:
    assert _tagged()
    assert _tagged() - _expanded() == set()


def test_the_smoke_fail_bucket_must_exit_1_with_every_row_failed() -> None:
    """A negated step passes on any non-zero exit: a crash, or a run whose credential was dead."""
    steps = recipe("test-smoke")
    assert not [line for line in steps if line.startswith("!")]
    [run] = [line for line in steps if "--tags smoke-fail" in line]
    assert not run.lstrip("@").startswith("-")
    assert run.endswith("--run-dir $(SMOKE_OUT)/fail; test $$? -eq 1")
    assert steps[steps.index(run) + 1] == "uv run python -m tools.check_smoke_fail $(SMOKE_OUT)/fail"


def test_no_target_starts_workers_by_core_count() -> None:
    assert "-n auto" not in (REPO / "Makefile").read_text(encoding="utf-8")
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    addopts = pyproject["tool"]["pytest"]["ini_options"]["addopts"]
    assert not [option for option in addopts if option.startswith(("-n", "--numprocesses"))]


@pytest.mark.skipif(os.name == "nt", reason="a bash script: POSIX only")
@pytest.mark.parametrize(
    ("subject", "exit_code"),
    [
        ("spike(plan): x", 0),
        ("feat(env): 2/5 — x", 0),
        ("fix!: x", 0),
        ("Merge branch 'x'", 0),
        ("nope: x", 1),
        ("feat x", 1),
    ],
)
def test_the_commit_script_accepts_a_conventional_subject(tmp_path: Path, subject: str, exit_code: int) -> None:
    message = tmp_path / "COMMIT_EDITMSG"
    message.write_text(f"{subject}\n\nbody\n", encoding="utf-8")
    result = subprocess.run(
        [str(REPO / "tools" / "check_commit_msg.sh"), str(message)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    assert result.returncode == exit_code, result.stdout
