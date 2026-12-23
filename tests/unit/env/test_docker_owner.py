"""The owner sweep's selection, judged without a daemon (ADR 0010).

`tests/contract/env/test_owner_sweep.py` proves the removal against a real daemon; here the
`docker` client and `os.kill` are scripted, so each owner label gets its own case.
"""

from __future__ import annotations

import subprocess

import pytest

from coder_eval.env import docker_owner
from coder_eval.env.docker_args import OWNER_HOST_LABEL, OWNER_PID_LABEL
from coder_eval.env.docker_owner import probe, remove_orphaned_containers, this_process


DEAD = 4001
LIVE = 4002
FORBIDDEN = 4003


class ScriptedDocker:
    """`probe`, recorded: `ps` lists ``listed`` with ``ps_returncode``; `rm` answers ``rm_returncode``."""

    def __init__(self, listed: str) -> None:
        self.listed = listed
        self.ps_returncode = 0
        self.rm_returncode = 0
        self.rm_stderr = ""
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *argv: str) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(argv)
        if argv[1] == "ps":
            return subprocess.CompletedProcess(list(argv), self.ps_returncode, stdout=self.listed.encode(), stderr=b"")
        return subprocess.CompletedProcess(list(argv), self.rm_returncode, stdout=b"", stderr=self.rm_stderr.encode())

    def removed(self) -> list[tuple[str, ...]]:
        return [call[3:] for call in self.calls if call[1:3] == ("rm", "-f")]


def _kill(pid: int, signal: int) -> None:
    assert signal == 0, "the sweep only asks whether the pid exists"
    if pid == DEAD:
        raise ProcessLookupError(pid)
    if pid == FORBIDDEN:
        raise PermissionError(pid)


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch) -> ScriptedDocker:
    scripted = ScriptedDocker("")
    monkeypatch.setattr(docker_owner, "probe", scripted)
    monkeypatch.setattr(docker_owner.os, "kill", _kill)
    return scripted


class TestTheSelection:
    def test_a_dead_owners_container_is_removed(self, docker: ScriptedDocker) -> None:
        docker.listed = f"dead1 {DEAD}\n"
        assert remove_orphaned_containers("docker") == ["dead1"]
        assert docker.removed() == [("dead1",)]

    def test_a_live_owners_container_is_kept(self, docker: ScriptedDocker) -> None:
        docker.listed = f"live1 {LIVE}\n"
        assert remove_orphaned_containers("docker") == []
        assert docker.removed() == []

    @pytest.mark.parametrize("label", ["", "not-a-pid", "12.5"])
    def test_a_label_that_is_not_a_pid_is_kept(self, docker: ScriptedDocker, label: str) -> None:
        docker.listed = f"odd1 {label}\n"
        assert remove_orphaned_containers("docker") == []

    @pytest.mark.parametrize("label", ["0", "-1"])
    def test_a_pid_that_is_not_positive_is_kept(self, docker: ScriptedDocker, label: str) -> None:
        """`os.kill(0, 0)` asks about the whole process group, and `-1` about every process."""
        docker.listed = f"odd1 {label}\n"
        assert remove_orphaned_containers("docker") == []

    def test_a_pid_this_user_may_not_signal_is_alive(self, docker: ScriptedDocker) -> None:
        docker.listed = f"theirs {FORBIDDEN}\n"
        assert remove_orphaned_containers("docker") == []

    def test_a_pid_too_large_for_the_platform_is_kept(
        self, docker: ScriptedDocker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def overflow(pid: int, signal: int) -> None:
            raise OverflowError(pid, signal)

        monkeypatch.setattr(docker_owner.os, "kill", overflow)
        docker.listed = f"huge {2**70}\n"
        assert remove_orphaned_containers("docker") == []

    def test_it_returns_every_removed_id_and_removes_them_in_one_call(self, docker: ScriptedDocker) -> None:
        docker.listed = f"dead1 {DEAD}\nlive1 {LIVE}\ndead2 {DEAD}\nodd1 \n"
        assert remove_orphaned_containers("docker") == ["dead1", "dead2"]
        assert docker.removed() == [("dead1", "dead2")]

    def test_it_lists_only_this_hosts_labelled_containers(self, docker: ScriptedDocker) -> None:
        """Another host's container on a shared daemon is filtered out by the daemon itself."""
        remove_orphaned_containers("/usr/bin/docker")
        assert docker.calls == [
            (
                "/usr/bin/docker",
                "ps",
                "-a",
                "--filter",
                f"label={OWNER_HOST_LABEL}={this_process().host}",
                "--format",
                f'{{{{.ID}}}} {{{{.Label "{OWNER_PID_LABEL}"}}}}',
            )
        ]

    def test_a_daemon_that_does_not_answer_removes_nothing(self, docker: ScriptedDocker) -> None:
        """A failed `ps` is not read, even when it printed a line that names a dead owner."""
        docker.listed = f"dead1 {DEAD}\n"
        docker.ps_returncode = 1
        assert remove_orphaned_containers("docker") == []
        assert docker.calls[1:] == []

    def test_a_failed_removal_returns_nothing_and_warns(
        self, docker: ScriptedDocker, caplog: pytest.LogCaptureFixture
    ) -> None:
        docker.listed = f"dead1 {DEAD}\ndead2 {DEAD}\n"
        docker.rm_returncode = 1
        docker.rm_stderr = "Error response from daemon: busy\n"
        with caplog.at_level("INFO", logger="coder_eval.env.docker_owner"):
            assert remove_orphaned_containers("docker") == []
        assert docker.removed() == [("dead1", "dead2")]
        assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
            (
                "WARNING",
                "could not remove 2 container(s) whose owner process is gone: dead1 dead2: "
                "Error response from daemon: busy",
            )
        ]

    def test_a_removal_is_logged_with_its_ids(self, docker: ScriptedDocker, caplog: pytest.LogCaptureFixture) -> None:
        docker.listed = f"dead1 {DEAD}\n"
        with caplog.at_level("INFO", logger="coder_eval.env.docker_owner"):
            remove_orphaned_containers("docker")
        assert [r.getMessage() for r in caplog.records] == ["removed 1 container(s) whose owner process is gone: dead1"]

    def test_nothing_removed_logs_nothing(self, docker: ScriptedDocker, caplog: pytest.LogCaptureFixture) -> None:
        docker.listed = f"live1 {LIVE}\n"
        with caplog.at_level("INFO", logger="coder_eval.env.docker_owner"):
            remove_orphaned_containers("docker")
        assert caplog.records == []


class TestTheProbe:
    def test_a_docker_that_is_not_on_path_is_absent(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("INFO", logger="coder_eval.env.docker_owner"):
            answered = probe("coder-eval-no-such-docker-binary", "ps")
        assert (answered.returncode, answered.stdout) == (1, b"")
        assert [r.getMessage() for r in caplog.records] == ["coder-eval-no-such-docker-binary could not be started"]

    def test_a_daemon_that_times_out_is_absent(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def hang(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            raise subprocess.TimeoutExpired(argv, 30)

        monkeypatch.setattr(docker_owner.subprocess, "run", hang)
        with caplog.at_level("INFO", logger="coder_eval.env.docker_owner"):
            answered = probe("docker", "ps")
        assert (answered.returncode, answered.stdout, answered.stderr) == (1, b"", b"docker did not answer")
        assert [r.getMessage() for r in caplog.records] == ["docker did not answer in 30 s"]

    def test_the_probe_reads_no_stdin_and_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict[str, object] = {}

        def record(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            seen.update(kwargs)
            return subprocess.CompletedProcess(list(argv), returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(docker_owner.subprocess, "run", record)
        probe("docker", "ps")
        assert seen["stdin"] == subprocess.DEVNULL
        assert seen["timeout"] == docker_owner.PROBE_TIMEOUT_SECONDS

    def test_an_absent_docker_makes_the_whole_sweep_remove_nothing(self) -> None:
        """What a run sees when `DOCKER` fell back to a bare name that is not on PATH."""
        assert remove_orphaned_containers("coder-eval-no-such-docker-binary") == []


class TestTheExitNet:
    def test_a_hung_rm_leaves_the_later_containers_removed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        removed: list[str] = []

        def run(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
            if argv[-1] == "hangs":
                raise subprocess.TimeoutExpired(argv, 30)
            if argv[-1] == "unstartable":
                raise OSError("docker is gone")
            removed.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0)

        monkeypatch.setattr(docker_owner.subprocess, "run", run)
        monkeypatch.setattr(docker_owner, "LIVE_CONTAINERS", {"hangs", "live"})
        monkeypatch.setattr(docker_owner, "UNREMOVED", {"unstartable", "created"})
        docker_owner._remove_at_exit()
        assert sorted(removed) == ["created", "live"]
        assert set() == docker_owner.LIVE_CONTAINERS
        assert set() == docker_owner.UNREMOVED
