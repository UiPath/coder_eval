"""``write_text_atomic`` and ``append_line_atomic``: the store's two write primitives.

The cases pin the symlink and stale-temp defects that make a record unwritable or a victim file
overwritable.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from coder_eval.pipeline import run_layout
from coder_eval.pipeline.run_layout import NoFollowFileHandler, append_line_atomic, write_text_atomic


def test_an_ordinary_write_leaves_the_file_and_no_temp(tmp_path: Path) -> None:
    target = tmp_path / "execution.json"
    write_text_atomic(target, "hello")
    assert target.read_text(encoding="utf-8") == "hello"
    assert not list(tmp_path.glob("*.tmp"))


def test_a_symlink_at_the_temp_name_is_never_followed(tmp_path: Path) -> None:
    """The random half is pinned here because an attacker cannot guess it — the point is that
    ``O_NOFOLLOW`` refuses even if they could."""
    victim = tmp_path / "victim"
    victim.write_text("keep me", encoding="utf-8")
    target = tmp_path / "execution.json"
    (tmp_path / f"execution.json.{os.getpid()}.deadbeef.tmp").symlink_to(victim)

    with (
        patch.object(run_layout.secrets, "token_hex", return_value="deadbeef"),
        # The errno is EEXIST or ELOOP by platform, so no message is stable.
        pytest.raises(OSError),  # noqa: PT011
    ):
        write_text_atomic(target, "attacker content")

    assert victim.read_text(encoding="utf-8") == "keep me"


def test_a_stale_temp_file_does_not_wedge_the_write(tmp_path: Path) -> None:
    """Under a FIXED temp name a leftover from a hard kill turned ``O_EXCL`` into a permanent
    refusal to persist the record, so a resume re-ran the task and paid for the agent again."""
    target = tmp_path / "execution.json"
    (tmp_path / "execution.json.tmp").write_text("leftover from a hard kill", encoding="utf-8")

    write_text_atomic(target, "hello")

    assert target.read_text(encoding="utf-8") == "hello"


def test_the_record_is_readable_by_other_uids(tmp_path: Path) -> None:
    """The docker driver writes as root into the bind mount and the host reads back as the
    invoking uid, so a 0600 record raises PermissionError for every docker-driver task."""
    if os.name == "nt":
        pytest.skip("Windows has no POSIX mode bits")
    target = tmp_path / "execution.json"
    write_text_atomic(target, "hello")

    mode = target.stat().st_mode & 0o777
    assert mode & 0o044, f"the record is not group/other-readable: {mode:#o}"
    assert not mode & 0o022, f"the record is group/other-writable: {mode:#o}"


def test_a_failed_write_leaves_no_temp_file(tmp_path: Path) -> None:
    target = tmp_path / "execution.json"
    with patch("os.replace", side_effect=OSError("boom")), pytest.raises(OSError, match="boom"):
        write_text_atomic(target, "hello")
    assert not list(tmp_path.glob("*.tmp"))


def test_a_failed_write_leaves_the_previous_record_intact(tmp_path: Path) -> None:
    target = tmp_path / "execution.json"
    write_text_atomic(target, "first")
    with patch("os.replace", side_effect=OSError("boom")), pytest.raises(OSError, match="boom"):
        write_text_atomic(target, "second")
    assert target.read_text(encoding="utf-8") == "first"


def test_a_symlink_at_the_final_path_does_not_reach_its_target(tmp_path: Path) -> None:
    """``os.replace`` overwrites the link itself, so a planted link cannot redirect the record."""
    victim = tmp_path / "victim"
    victim.write_text("keep me", encoding="utf-8")
    target = tmp_path / "execution.json"
    target.symlink_to(victim)

    write_text_atomic(target, "hello")

    assert victim.read_text(encoding="utf-8") == "keep me"
    assert target.read_text(encoding="utf-8") == "hello"
    assert not target.is_symlink()


def test_append_adds_one_terminated_line_per_call(tmp_path: Path) -> None:
    target = tmp_path / "rows.jsonl"
    append_line_atomic(target, '{"a": 1}')
    append_line_atomic(target, '{"a": 2}')
    assert target.read_text(encoding="utf-8") == '{"a": 1}\n{"a": 2}\n'


def test_append_creates_the_file_group_readable(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("Windows has no POSIX mode bits")
    target = tmp_path / "rows.jsonl"
    append_line_atomic(target, "x")
    assert target.stat().st_mode & 0o044


def test_an_append_after_an_unterminated_fragment_stays_its_own_line(tmp_path: Path) -> None:
    """The real crash-during-append shape: the fragment has no trailing newline. Without a
    repair the next line is glued onto it, so the crash loses the NEXT row as well as its own."""
    target = tmp_path / "rows.jsonl"
    target.write_text('{"ok": 1}\n{"tor', encoding="utf-8")

    append_line_atomic(target, '{"ok": 2}')

    lines = [line for line in target.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines[0] == '{"ok": 1}'
    assert lines[-1] == '{"ok": 2}'


def test_the_repair_does_not_add_a_blank_line_to_a_healthy_file(tmp_path: Path) -> None:
    target = tmp_path / "rows.jsonl"
    append_line_atomic(target, "a")
    append_line_atomic(target, "b")
    assert target.read_text(encoding="utf-8") == "a\nb\n"


class _Flaky:
    """``os.open`` or ``os.replace`` that raises ``errors`` first, one per call, then does the real thing."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, name: str, *errors: OSError) -> None:
        self.calls = 0
        self._errors = list(errors)
        self._real = getattr(os, name)
        monkeypatch.setattr(os, name, self)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self._errors:
            raise self._errors.pop(0)
        return self._real(*args, **kwargs)


def _append(target: Path) -> None:
    append_line_atomic(target, "row")


def _write(target: Path) -> None:
    write_text_atomic(target, "row\n")


def _log(target: Path) -> None:
    handler = NoFollowFileHandler(target)
    handler.stream.write("row\n")
    handler.close()


SHARED_SITES = pytest.mark.parametrize(
    ("name", "operation"),
    [("open", _append), ("replace", _write), ("open", _log)],
    ids=["append-open", "write-replace", "log-open"],
)


@SHARED_SITES
def test_a_windows_sharing_violation_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, operation: Callable[[Path], None]
) -> None:
    """A scanner holds a new file for a moment; the write waits it out."""
    monkeypatch.setattr(run_layout, "_SHARING_TRIES", 3)
    target = tmp_path / "rows.jsonl"
    flaky = _Flaky(monkeypatch, name, PermissionError(13, "held"), PermissionError(13, "held"))
    operation(target)
    assert (flaky.calls, target.read_text(encoding="utf-8")) == (3, "row\n")


@SHARED_SITES
def test_a_sharing_violation_that_lasts_raises_after_the_last_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, operation: Callable[[Path], None]
) -> None:
    monkeypatch.setattr(run_layout, "_SHARING_TRIES", 3)
    flaky = _Flaky(monkeypatch, name, *(PermissionError(13, f"held {n}") for n in range(4)))
    with pytest.raises(PermissionError, match="held 2"):
        operation(tmp_path / "rows.jsonl")
    assert flaky.calls == 3
    assert not list(tmp_path.glob("*.tmp"))


@SHARED_SITES
def test_another_os_error_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, operation: Callable[[Path], None]
) -> None:
    monkeypatch.setattr(run_layout, "_SHARING_TRIES", 3)
    flaky = _Flaky(monkeypatch, name, FileNotFoundError(2, "gone"))
    with pytest.raises(FileNotFoundError, match="gone"):
        operation(tmp_path / "rows.jsonl")
    assert flaky.calls == 1


@pytest.mark.skipif(os.name == "nt", reason="the retry is Windows only")
@SHARED_SITES
def test_a_posix_permission_error_raises_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, operation: Callable[[Path], None]
) -> None:
    flaky = _Flaky(monkeypatch, name, PermissionError(13, "denied"))
    with pytest.raises(PermissionError, match="denied"):
        operation(tmp_path / "rows.jsonl")
    assert flaky.calls == 1
