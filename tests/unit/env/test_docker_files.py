"""The container reads prove that their script ran, or raise `EnvError` (ADR 0012)."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

import pytest

from coder_eval.env import docker_files
from coder_eval.env.docker_files import EXIT_TRAILER
from coder_eval.env.docker_proc import DOCKER_START_TIMEOUT_SECONDS, Grader
from coder_eval.env.protocol import EnvError
from coder_eval.schema.records.execution import CommandResult


NOT_RUN = {
    "timeout": CommandResult(command="d", error="timed out after 30s"),
    "daemon": CommandResult(command="d", exit_code=1, stderr="Error response from daemon: No such container: c"),
    "no exec binary": CommandResult(command="d", exit_code=127, stderr="exec: sh: not found"),
}


def ran(code: int, stdout: str = "") -> CommandResult:
    """The docker exec ran the script, and the script exited ``code``."""
    return CommandResult(command="d", exit_code=0, stdout=f"{stdout}\n{EXIT_TRAILER}{code}")


class FakeGrader:
    """The grader layer, recorded with each script's timeout. The first key found in a script picks its answer."""

    def __init__(self, answers: Mapping[str, CommandResult]) -> None:
        self.answers = dict(answers)
        self.scripts: list[str] = []
        self.timeouts: list[float] = []

    async def __call__(self, script: str, *, timeout_seconds: float = 0) -> CommandResult:
        self.scripts.append(script)
        self.timeouts.append(timeout_seconds)
        return next((answer for key, answer in self.answers.items() if key in script), ran(0))


class TestTheWrapper:
    async def test_every_script_ends_with_the_exit_trailer(self) -> None:
        grader = FakeGrader({})
        await docker_files.exists(grader, "/w/a")
        assert grader.scripts == [f"( test -e /w/a ); printf '\\n{EXIT_TRAILER}%d' $?"]


class TestRead:
    async def test_a_readable_file_is_its_bytes(self) -> None:
        grader = FakeGrader({"base64 ": ran(0, base64.b64encode(b"hello").decode())})
        assert await docker_files.read(grader, "/w/a") == b"hello"

    async def test_a_line_wrapped_reply_is_its_bytes(self) -> None:
        content = bytes(range(256)) * 2
        encoded = base64.b64encode(content).decode()
        wrapped = "\n".join(encoded[i : i + 76] for i in range(0, len(encoded), 76))
        grader = FakeGrader({"base64 ": ran(0, wrapped)})
        assert await docker_files.read(grader, "/w/a") == content

    async def test_a_reply_with_a_non_base64_character_is_an_env_error(self) -> None:
        """A corrupted reply must not decode to content the file never held."""
        grader = FakeGrader({"base64 ": ran(0, "aGVs!bG8=")})
        with pytest.raises(EnvError, match="decode /w/a"):
            await docker_files.read(grader, "/w/a")

    async def test_probe_3_is_a_directory(self) -> None:
        with pytest.raises(IsADirectoryError):
            await docker_files.read(FakeGrader({"exit 3": ran(3)}), "/w/d")

    async def test_the_probe_refuses_what_is_not_a_regular_file(self) -> None:
        """A FIFO or a device passes `[ -r ]`, then `base64` blocks until the client times out."""
        grader = FakeGrader({"exit 3": ran(4)})
        with pytest.raises(FileNotFoundError):
            await docker_files.read(grader, "/w/fifo")
        assert "[ ! -f /w/fifo ] || [ ! -r /w/fifo ]" in grader.scripts[0]

    async def test_probe_4_is_not_there(self) -> None:
        with pytest.raises(FileNotFoundError):
            await docker_files.read(FakeGrader({"exit 3": ran(4)}), "/w/nope")

    async def test_an_exit_code_the_script_never_gives_is_an_env_error(self) -> None:
        with pytest.raises(EnvError, match="/w/a"):
            await docker_files.read(FakeGrader({"exit 3": ran(2)}), "/w/a")

    async def test_a_failed_base64_after_a_clean_probe_is_an_env_error(self) -> None:
        with pytest.raises(EnvError, match="/w/a"):
            await docker_files.read(FakeGrader({"base64 ": ran(1)}), "/w/a")

    @pytest.mark.parametrize("answer", NOT_RUN.values(), ids=NOT_RUN.keys())
    async def test_a_base64_that_did_not_run_is_an_env_error(self, answer: CommandResult) -> None:
        with pytest.raises(EnvError):
            await docker_files.read(FakeGrader({"base64 ": answer}), "/w/a")


READS: dict[str, Callable[[Grader], Awaitable[object]]] = {
    "read": lambda grader: docker_files.read(grader, "/w/a"),
    "walk": lambda grader: docker_files.walk(grader, "/w"),
    "exists": lambda grader: docker_files.exists(grader, "/w/a"),
    "is_directory": lambda grader: docker_files.is_directory(grader, "/w/a"),
    "realpath": lambda grader: docker_files.realpath(grader, "/w/a"),
}


class TestAReadThatDidNotRun:
    @pytest.mark.parametrize("answer", NOT_RUN.values(), ids=NOT_RUN.keys())
    @pytest.mark.parametrize("call", READS.values(), ids=READS.keys())
    async def test_it_is_an_env_error_not_an_answer(
        self, call: Callable[[Grader], Awaitable[object]], answer: CommandResult
    ) -> None:
        """Docker exits 1 for its own failures too, so only a missing trailer can say so."""
        with pytest.raises(EnvError):
            await call(FakeGrader({"": answer}))

    async def test_a_trailer_that_is_not_a_number_is_no_trailer(self) -> None:
        answer = CommandResult(command="d", exit_code=0, stdout=f"\n{EXIT_TRAILER}x")
        with pytest.raises(EnvError):
            await docker_files.exists(FakeGrader({"": answer}), "/w/a")


class TestWalk:
    async def test_a_clean_find_is_sorted_and_relative(self) -> None:
        grader = FakeGrader({"find ": ran(0, "/w/z.py\0/w/a/b.py\0/elsewhere/x\0")})
        assert await docker_files.walk(grader, "/w") == ["a/b.py", "z.py"]

    async def test_a_find_that_hit_an_unreadable_directory_is_its_partial_list(self) -> None:
        assert await docker_files.walk(FakeGrader({"find ": ran(1, "/w/a.py\0")}), "/w") == ["a.py"]

    async def test_a_file_named_like_the_trailer_cannot_fake_it(self) -> None:
        grader = FakeGrader({"find ": ran(0, f"/w/x\n{EXIT_TRAILER}0\0/w/y\0")})
        assert await docker_files.walk(grader, "/w") == [f"x\n{EXIT_TRAILER}0", "y"]

    async def test_an_absent_root_is_empty(self) -> None:
        assert await docker_files.walk(FakeGrader({"find ": ran(1)}), "/w") == []

    async def test_a_find_code_other_than_0_or_1_is_an_env_error(self) -> None:
        with pytest.raises(EnvError, match="/w"):
            await docker_files.walk(FakeGrader({"find ": ran(2, "/w/a.py\0")}), "/w")


class TestTheTests:
    async def test_exists_is_the_scripts_own_code(self) -> None:
        assert await docker_files.exists(FakeGrader({"test -e": ran(0)}), "/w/a")
        assert not await docker_files.exists(FakeGrader({"test -e": ran(1)}), "/w/a")

    async def test_is_directory_is_the_scripts_own_code(self) -> None:
        assert await docker_files.is_directory(FakeGrader({"-d ": ran(0)}), "/w/a")
        assert not await docker_files.is_directory(FakeGrader({"-d ": ran(1)}), "/w/a")

    @pytest.mark.parametrize("code", [2, 126, 127])
    @pytest.mark.parametrize("call", ["exists", "is_directory"])
    async def test_a_code_other_than_0_or_1_is_an_env_error(self, call: str, code: int) -> None:
        with pytest.raises(EnvError, match="/w/a"):
            await READS[call](FakeGrader({"": ran(code)}))

    async def test_realpath_is_what_readlink_printed(self) -> None:
        assert await docker_files.realpath(FakeGrader({"readlink": ran(0, "/w/b\n")}), "/w/a") == "/w/b"

    @pytest.mark.parametrize("answer", [ran(1), ran(0), ran(0, " \n")], ids=["exit 1", "exit 0 and empty", "blank"])
    async def test_realpath_raises_when_nothing_resolved(self, answer: CommandResult) -> None:
        """busybox `readlink -f` of a link chain past its depth exits 1 and prints nothing: the path
        itself would read as resolved, and a containment check would pass on it."""
        with pytest.raises(FileNotFoundError, match="/w/a"):
            await docker_files.realpath(FakeGrader({"readlink": answer}), "/w/a")


FAILED = CommandResult(command="d", exit_code=1, stderr="rm: can't remove '/w/a': Read-only file system")
"""A docker exec that ran and failed: the write helpers read ``exit_code``, not the read trailer."""


class TestRemove:
    """A removal that failed runs once more (ADR 0010#late-grader-start-does-nothing)."""

    async def test_a_failed_rm_is_an_env_error_naming_the_path(self) -> None:
        grader = FakeGrader({"rm -rf": FAILED})
        with pytest.raises(EnvError, match="remove /w/a"):
            await docker_files.remove(grader, "/w/a")
        assert grader.scripts == ["rm -rf /w/a"] * 2

    async def test_a_timed_out_rm_is_an_env_error(self) -> None:
        grader = FakeGrader({"rm -rf": NOT_RUN["timeout"]})
        with pytest.raises(EnvError, match="timed out"):
            await docker_files.remove(grader, "/w/a")
        assert grader.scripts == ["rm -rf /w/a"] * 2

    async def test_a_removal_that_timed_out_once_succeeds(self) -> None:
        grader = FakeGrader({"rm -rf": NOT_RUN["timeout"]})
        clean = grader.__call__

        async def once_late(script: str, *, timeout_seconds: float = 0) -> CommandResult:
            answer = await clean(script, timeout_seconds=timeout_seconds)
            grader.answers.clear()
            return answer

        await docker_files.remove(once_late, "/w/a")
        assert grader.scripts == ["rm -rf /w/a"] * 2
        assert grader.timeouts == [DOCKER_START_TIMEOUT_SECONDS] * 2

    async def test_a_clean_rm_is_no_error(self) -> None:
        grader = FakeGrader({"rm -rf": CommandResult(command="d", exit_code=0)})
        await docker_files.remove(grader, "/w/a")
        assert grader.scripts == ["rm -rf /w/a"]


class TestMakeDir:
    async def test_a_failed_mkdir_is_an_env_error_naming_the_path(self) -> None:
        with pytest.raises(EnvError, match="could not create /opt/x: "):
            await docker_files.make_dir(FakeGrader({"mkdir -p": FAILED}), "/opt/x")

    async def test_a_clean_mkdir_quotes_the_path(self) -> None:
        grader = FakeGrader({"mkdir -p": CommandResult(command="d", exit_code=0)})
        await docker_files.make_dir(grader, "/opt/a b")
        assert grader.scripts == ["mkdir -p '/opt/a b'"]


class RecordingCopier:
    def __init__(self) -> None:
        self.copies: list[tuple[str, str]] = []

    async def __call__(self, source: str, destination: str) -> CommandResult:
        self.copies.append((source, destination))
        return CommandResult(command="docker cp", exit_code=0)


class TestUpload:
    async def test_a_failed_parent_is_an_env_error_and_nothing_is_copied(self, tmp_path: Path) -> None:
        local = tmp_path / "x.txt"
        local.write_text("x", encoding="utf-8")
        copier = RecordingCopier()
        with pytest.raises(EnvError, match="create /w/new"):
            await docker_files.upload(FakeGrader({"mkdir -p": FAILED}), None, copier, local, "/w/new/x.txt", "c", None)
        assert copier.copies == []

    async def test_a_failed_no_owner_chmod_is_an_env_error(self, tmp_path: Path) -> None:
        local = tmp_path / "x.txt"
        local.write_text("x", encoding="utf-8")
        grader = FakeGrader({"mkdir -p": CommandResult(command="d", exit_code=0), "chmod": FAILED})
        with pytest.raises(EnvError, match=r"set mode 0644 on /w/x\.txt"):
            await docker_files.upload(grader, None, RecordingCopier(), local, "/w/x.txt", "c", 0o644)
