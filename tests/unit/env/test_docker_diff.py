"""The `docker diff` mask: what a clean run writes anyway, and what the agent changed on purpose.

`Integrity.changed_outside_workspace` is what a reader of a grade sees, so a mask that is too
wide hides a tampered tool and one that is too narrow buries it in noise. These cases pin
the parse and the mask against the raw output that a clean container produces.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coder_eval.env.docker_args import extra_mounts
from coder_eval.env.docker_files import DIFF_MASK_PREFIXES, diff_paths, is_masked
from coder_eval.env.protocol import EnvSpec
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import DockerDriverConfig, SandboxConfig


SPIKE_OUTPUT = """A /work
C /opt
A /opt/coder-eval/grader
C /usr
C /usr/sbin
A /usr/sbin/docker-init
C /root
A /root/.cache
A /root/.bashrc
A /usr/local/bin/x
C /bin
C /bin/cat
"""

MASK = DIFF_MASK_PREFIXES
"""The driver's own list, not a retyped copy: a mask the tests and the code disagree on is
the defect these cases exist to catch."""


class TestDiffPaths:
    def test_the_marker_is_dropped(self) -> None:
        assert diff_paths("A /work\nC /root\nD /gone\n") == ["/work", "/root", "/gone"]

    def test_an_empty_output_is_no_paths(self) -> None:
        assert diff_paths("") == []

    def test_a_line_without_a_marker_is_ignored(self) -> None:
        assert diff_paths("no-marker-here\nA /real\n") == ["/real"]

    def test_a_path_with_a_space_survives(self) -> None:
        assert diff_paths("A /work/my file.txt\n") == ["/work/my file.txt"]


class TestTheMask:
    @pytest.mark.parametrize(
        "path",
        [
            "/work",
            "/work/src/app.py",
            "/opt/coder-eval",
            "/opt/coder-eval/grader",
            "/root/.cache/uv",
            DIFF_MASK_PREFIXES[2] + "/x",
        ],
        ids=["mount-point", "under-workspace", "framework", "grader", "a-cache", "a-scratch-file"],
    )
    def test_what_a_clean_run_writes_anywayis_masked(self, path: str) -> None:
        assert is_masked(path, MASK)

    @pytest.mark.parametrize(
        "path",
        ["/usr/local/bin/x", "/bin/cat", "/root/.bashrc", "/etc/passwd"],
        ids=["a-planted-tool", "a-replaced-tool", "a-shell-profile", "a-system-file"],
    )
    def test_what_the_agent_changed_survives(self, path: str) -> None:
        assert not is_masked(path, MASK)

    @pytest.mark.parametrize("path", ["/opt", "/usr", "/usr/sbin", "/root"], ids=["opt", "usr", "usr-sbin", "root"])
    def test_an_ancestor_of_a_masked_pathis_masked(self, path: str) -> None:
        """`docker diff` reports ``C /usr`` only because `--init` added a file under it."""
        assert is_masked(path, MASK)

    def test_a_sibling_of_a_masked_path_is_not_masked(self) -> None:
        """``/workspace`` is not under ``/work``; a prefix test without the separator would say it is."""
        assert not is_masked("/workspace/app.py", MASK)
        assert not is_masked("/opt/coder-eval-other", MASK)

    def test_the_spike_output_reduces_to_what_the_agent_did(self) -> None:
        """Detector D's three planted changes survive; the fourteen lines of noise do not."""
        surviving = sorted({path for path in diff_paths(SPIKE_OUTPUT) if not is_masked(path, MASK)})
        assert surviving == ["/bin", "/bin/cat", "/root/.bashrc", "/usr/local/bin/x"]


class TestExtraMountDestinations:
    def test_an_extra_mount_joins_the_mask(self, tmp_path: Path) -> None:
        """Its contents are the host's, not the agent's work, so `docker diff` listing it is noise."""
        source = tmp_path / "data"
        source.mkdir()
        spec = EnvSpec(
            workspace=tmp_path / "ws",
            preservation=PreservationMode.MOVE_ON_WRITE,
            sandbox=SandboxConfig(
                driver="docker",
                docker=DockerDriverConfig(image="i", extra_mounts=[f"{source}:/data:rw"]),
            ),
            task_id="t",
            capture_ignore=frozenset(),
            environ={},
        )
        assert [mount.destination for mount in extra_mounts(spec)] == ["/data"]
        assert is_masked("/data/file", (*MASK, "/data"))
