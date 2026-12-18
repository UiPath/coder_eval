"""The whole live corpus, rendered, frozen.

This is the one place a reviewer reads what ``plan`` actually says about every task. A change to
the rendering, the lineage, the contract check or the corpus shows up here as a diff, which is
the point. Regenerate deliberately with ``UPDATE_SNAPSHOTS=1``.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coder_eval import __version__
from coder_eval.env.host import HostCli
from coder_eval.resolve.load import load_experiments
from coder_eval.resolve.options import PlanOptions
from coder_eval.resolve.plan import Plan, compile_plan
from coder_eval.resolve.render import render_plan
from coder_eval.schema.settings import Settings
from coder_eval.testing.goldens import REGENERATE, regenerating
from tests.corpus import own_task_files
from tests.unit.resolve.conftest import KEYED_HARNESS_SETTINGS, REPO


SNAPSHOT = Path(__file__).parent / "snapshots" / "plan_corpus.txt"

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="the snapshot holds POSIX paths, and plan refuses the corpus's docker tasks on Windows"
)


def _settings() -> Settings:
    """Every credential the corpus needs, named here rather than read from the shell.

    The package's fixture clears the environment `Settings` reads, so a task whose `preflight`
    wants a key is refused unless this says otherwise — and the snapshot is what a reviewer reads
    to see that it was not. Direct Anthropic here; the antigravity tasks' Gemini key is
    `KEYED_HARNESS_SETTINGS`. Built at call time, after that fixture, so a shell's `API_BACKEND`
    does not reach it.
    """
    return Settings(anthropic_api_key="test-key")


def _fixed_probe(executable: str) -> HostCli | None:
    """A fixed answer: what this machine happens to have installed is not the subject."""
    return HostCli(path=f"/usr/bin/{executable}", version="0.0.0")


def _render() -> str:
    environ: dict[str, str] = {}
    experiment, default_experiment = load_experiments(None, environ=environ)
    task_files = own_task_files()
    result = compile_plan(
        task_files,
        experiment=experiment,
        default_experiment=default_experiment,
        options=PlanOptions(environ=environ, cwd=REPO),
        settings=_settings(),
        harness_settings=KEYED_HARNESS_SETTINGS,
        run_id="snapshot",
        created_at=datetime(2026, 3, 2, 12, 0, tzinfo=UTC),
    )
    assert isinstance(result, Plan), f"the corpus must compile: {result}"
    rendered = render_plan(result, anthropic_key=True, probe=_fixed_probe)
    return _mask(rendered)


VERSION_MARK = "<VERSION>"
"""What the running version is masked as, so a release bump does not rewrite the snapshot."""

ELLIPSIS = "\u2026"
"""What the renderer puts where it cut a value short."""

CUT_AFTER_A_MASK = re.compile(rf"(?P<label><REPO>)\S*?{ELLIPSIS}")
"""A masked path the renderer cut: where it cut depends on the checkout path's length, so the
kept tail, any non-space tail with a quote or a comma included, is dropped."""

TEMPLATE_DIGEST = re.compile(r"(?P<head>template digest: )[0-9a-f]{64}")
"""A template digest hashes the template's absolute path (plan identity), so it differs per
checkout; `tests/unit/resolve/test_compile_plan.py` tests the digest itself."""

SHORTEST_MASKED_PREFIX = 8
"""How little of a host path still has to be masked, so a short prefix cannot match by accident."""


def _mask(rendered: str) -> str:
    """Replace this checkout's paths, including one the renderer cut short.

    A whole path is replaced by name. A path the width limit cut mid-way is not a whole path any
    more, so the plain replace misses it and the absolute path of whoever regenerated the snapshot
    lands in the file -- where it matches on their machine and nowhere else. Only a prefix sitting
    immediately before the cut mark is masked, so nothing else can be caught by it.
    """
    rendered = rendered.replace(str(REPO), "<REPO>").replace(__version__, VERSION_MARK)
    for cut in range(len(str(REPO)), SHORTEST_MASKED_PREFIX, -1):
        rendered = rendered.replace(str(REPO)[:cut] + ELLIPSIS, "<REPO>" + ELLIPSIS)
    rendered = CUT_AFTER_A_MASK.sub(lambda match: match["label"] + ELLIPSIS, rendered)
    return TEMPLATE_DIGEST.sub(r"\g<head><DIGEST>", rendered)


def test_the_rendered_corpus_matches_the_frozen_snapshot() -> None:
    rendered = _render()
    if regenerating():
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT.write_text(rendered + "\n", encoding="utf-8")
        pytest.skip("snapshot regenerated")
    assert SNAPSHOT.is_file(), f"run {REGENERATE}=1 pytest tests/unit/resolve/test_plan_snapshot.py"
    assert rendered + "\n" == SNAPSHOT.read_text(encoding="utf-8")


def test_the_snapshot_names_no_host_path() -> None:
    """A snapshot that names the machine that wrote it matches nowhere else.

    The masking is applied after the renderer has cut long values short, so a path pushed past
    the width limit by an added field escapes a plain replace. This is what notices.
    """
    rendered = _render()
    assert str(REPO) not in rendered
    assert str(REPO)[: SHORTEST_MASKED_PREFIX + 1] not in rendered
    if SNAPSHOT.is_file():
        frozen = SNAPSHOT.read_text(encoding="utf-8")
        assert str(REPO) not in frozen
        assert str(REPO)[: SHORTEST_MASKED_PREFIX + 1] not in frozen


def test_the_snapshot_covers_the_whole_corpus() -> None:
    """A snapshot of a shrinking corpus would still match itself after a regeneration."""
    rendered = _render()
    summary = rendered.rsplit("\n", 1)[-1]
    planned = int(summary.split(" ", 1)[0])
    assert planned >= 50
    assert summary.endswith("0 skipped, 0 error(s)")
