"""A stored Claude stream replays where the vendor SDK is not importable at all.

The stream holds the CLI's own lines (``raw_kind: cli_line``), so nothing has to deserialise an
SDK object to read it back. The property is proved by an import block rather than a second
virtual environment: a subprocess that sets ``sys.modules["claude_agent_sdk"] = None`` makes
every import of it raise, which is what a machine without the package does. The script replays
through `ClaudeHarness` itself, so the whole host side of the plugin is proved free of the SDK;
only the adapter, which runs in the environment, imports it.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coder_eval_adapter.spawn import windows_environ
from tests.hermetic import hermetic_path


REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "src"
PLUGIN = REPO / "harnesses" / "coder_eval_claude"
STREAMS = REPO / "tests" / "contract" / "harness" / "claude-code"
DECODER_MODULES = sorted((PLUGIN / "coder_eval_claude").glob("*.py"))

CONVERTED_STREAMS = 9
"""The 0.12.7 turns that the conversion holds."""

RECORDED_STREAMS = 8
"""The live runs recorded against Claude Code, named ``live_*``.

Three single turns and one two-turn dialog on 2.1.278, and one billing
refusal on 2.1.286; and two broken streams and one compaction on 2.1.358 against a local stub."""

_REPLAY = """
import sys

sys.modules["claude_agent_sdk"] = None
try:
    import claude_agent_sdk
except ImportError:
    pass
else:
    raise SystemExit("the SDK import block did not take")

from coder_eval.testing import replay
from coder_eval_claude.harness import ClaudeHarness


for path in sys.argv[1:]:
    trajectory = replay(__import__("pathlib").Path(path), ClaudeHarness())
    print(path, len(trajectory.steps))
if "claude_agent_sdk" in {name for name in sys.modules if sys.modules[name] is not None}:
    raise SystemExit("something imported the SDK after all")
"""


def test_every_stream_replays_with_the_sdk_import_blocked() -> None:
    fixtures = sorted(STREAMS.glob("*.jsonl"))
    recorded = [path for path in fixtures if path.name.startswith("live_")]
    counted = (len(fixtures) - len(recorded), len(recorded))
    assert counted == (CONVERTED_STREAMS, RECORDED_STREAMS), (
        f"the corpus is {CONVERTED_STREAMS} converted streams and {RECORDED_STREAMS} recordings; "
        + f"found {[path.name for path in fixtures]}"
    )
    env = {
        "PATH": hermetic_path(),
        "PYTHONPATH": os.pathsep.join([str(SRC), str(PLUGIN)]),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", _REPLAY, *[str(path) for path in fixtures]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        env=env if os.name != "nt" else windows_environ(env),
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.splitlines()) == len(fixtures)


@pytest.mark.parametrize("module", DECODER_MODULES, ids=[path.stem for path in DECODER_MODULES])
def test_only_the_adapter_names_the_sdk(module: Path) -> None:
    """The host reads stored bytes and writes options as data, so the SDK is the adapter's alone."""
    imported = _imported_modules(module)
    names = {name for name in imported if name.split(".")[0] == "claude_agent_sdk"}
    if module.stem == "adapter":
        assert names, f"{module.name} runs the vendor client, so it imports the SDK"
    else:
        assert names == set(), f"{module.name} imports {sorted(names)}, which a replay cannot have"


def test_nothing_in_the_package_names_the_sdk() -> None:
    """The vendor dependency lives in the plugin distribution; `coder_eval` never sees it (arch#package-layout)."""
    offenders = [
        path.relative_to(REPO)
        for path in (SRC / "coder_eval").rglob("*.py")
        if "claude_agent_sdk" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def _imported_modules(module: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            found.add(node.module)
    return found
