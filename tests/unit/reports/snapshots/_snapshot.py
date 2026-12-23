"""Shared snapshot loader/asserter for committed report-output characterization tests.

``render_run_md`` is a pure function of its view, so its rendered text is byte-stable and
snapshotted verbatim with no scrubbing.

Regenerate the fixtures after an INTENTIONAL report-content change with::

    UPDATE_SNAPSHOTS=1 uv run pytest tests/unit/reports -n 0

and review the resulting ``.md`` diff before committing.
"""

from __future__ import annotations

from pathlib import Path

from coder_eval.testing.goldens import REGENERATE, regenerating


_SNAPSHOT_DIR = Path(__file__).parent


def assert_matches_snapshot(actual: str, name: str) -> None:
    """Compare ``actual`` against the committed ``<name>`` snapshot, or regenerate it.

    When ``UPDATE_SNAPSHOTS=1`` is set, writes ``actual`` to the fixture instead
    of comparing — the one-time bootstrap / intentional-change flow.
    """
    path = _SNAPSHOT_DIR / name
    if regenerating():
        path.write_text(actual + "\n", encoding="utf-8")
        return

    assert path.exists(), (
        f"Missing report snapshot {path.name}. Generate it once with "
        f"`{REGENERATE}=1 uv run pytest tests/unit/reports -n 0` "
        f"and commit it."
    )
    expected = path.read_text(encoding="utf-8").removesuffix("\n")
    assert actual == expected, (
        f"Report snapshot drift for {name!r}. The report output changed.\n"
        f"If this change is intentional, regenerate with {REGENERATE}=1 and review the diff."
    )
