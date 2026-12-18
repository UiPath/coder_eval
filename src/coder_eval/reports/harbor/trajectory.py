"""``--format harbor`` on ``run``/``execute``: the run root holds the replicate's ``trajectory.json``.

Harbor reads the trajectory from the agent's log directory, which is the run root. The replicate's
own file is already ATIF, so the copy is byte for byte; with no replicate or several replicates
holding one, a root file an earlier call copied is removed and the caller warns.
"""

from __future__ import annotations

from pathlib import Path

from coder_eval.pipeline.run_layout import TRAJECTORY_JSON
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.records.index import RunIndex


def flatten_trajectory(store: RunStore, index: RunIndex) -> Path | str:
    """Copy the single replicate's ``trajectory.json`` to the run root and answer where; else the warning."""
    flat = store.run_dir / TRAJECTORY_JSON
    found = [path for row in index.rows if (path := store.replicate_dir(row.key) / TRAJECTORY_JSON).is_file()]
    if len(found) != 1:
        flat.unlink(missing_ok=True)
        return f"--format harbor: {len(found)} replicates have a trajectory; the run root holds none"
    return store.export_file(flat, found[0].read_text(encoding="utf-8"))
