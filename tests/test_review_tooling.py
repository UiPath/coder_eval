"""The workflow scripts under ``.claude/workflows/`` parse as JavaScript.

A script is a workflow body with a top-level ``return`` and ``await``, so ``node --check`` reads
it inside an ``async function`` with each leading ``export`` removed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
REVIEW_WORKFLOWS = sorted((REPO / ".claude" / "workflows").glob("*.js"))
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not on PATH")


def _syntax_error(script: Path, scratch: Path) -> str:
    body = re.sub(r"^export ", "", script.read_text(encoding="utf-8"), flags=re.MULTILINE)
    wrapped = scratch / script.name
    wrapped.write_text(f"async function workflow() {{\n{body}\n}}\n", encoding="utf-8")
    done = subprocess.run(
        [NODE or "node", "--check", str(wrapped)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return done.stderr if done.returncode else ""


def test_there_are_review_workflows() -> None:
    assert REVIEW_WORKFLOWS


@pytest.mark.parametrize("script", REVIEW_WORKFLOWS, ids=lambda path: path.name)
def test_every_review_workflow_parses(tmp_path: Path, script: Path) -> None:
    assert _syntax_error(script, tmp_path) == ""


def test_the_check_notices_a_syntax_error(tmp_path: Path) -> None:
    script = tmp_path / "broken.js"
    script.write_text("export const meta = { name: 'x' }\nconst phase = await run((\nreturn phase\n", encoding="utf-8")
    scratch = tmp_path / "wrapped"
    scratch.mkdir()
    assert "SyntaxError" in _syntax_error(script, scratch)
