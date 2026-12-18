"""A test runs with none of git's repository variables, whatever shell or hook started pytest."""

from __future__ import annotations

import os
import shutil
import subprocess


GIT = shutil.which("git") or "git"


def test_no_git_repository_variable_reaches_a_test() -> None:
    names = subprocess.run(
        [GIT, "rev-parse", "--local-env-vars"], capture_output=True, text=True, encoding="utf-8", check=True, timeout=30
    ).stdout.split()
    assert "GIT_DIR" in names
    assert [name for name in names if name in os.environ] == []
