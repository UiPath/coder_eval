"""The wheel ships ``experiments/default.yaml``, so an installed coder-eval resolves outside a checkout.

The comparison is by bytes. A copy that differed only in a relative path would resolve
differently from a wheel, but ``experiments/default.yaml`` names no path value today (its three
``path`` mentions are comments).
"""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
PACKAGED = "coder_eval/resolve/default_experiment.yaml"


def test_the_wheel_ships_the_default_experiment(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH")
    subprocess.run(
        [uv, "build", "--package", "coder-eval", "--wheel", "--out-dir", tmp_path.as_posix()],
        cwd=REPO,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=300,
    )
    (wheel,) = tmp_path.glob("coder_eval-*.whl")
    with zipfile.ZipFile(wheel) as archive:
        assert archive.read(PACKAGED) == (REPO / "experiments" / "default.yaml").read_bytes()
