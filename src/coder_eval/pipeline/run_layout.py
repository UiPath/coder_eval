"""The run directory's names and its crash-safe writers; `RunStore` is their one user that writes a run."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import re
import secrets
from collections.abc import Callable
from datetime import datetime
from pathlib import Path, PurePosixPath

from coder_eval.env.host import past_sharing
from coder_eval.kernel import timing
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.plan import Plan


PLAN_JSON = "plan.json"
ROWS_JSONL = "rows.jsonl"
RUN_JSON = "run.json"
STREAM_JSONL = "stream.jsonl"
TRAJECTORY_JSON = "trajectory.json"
EXECUTION_JSON = "execution.json"
GRADES_JSONL = "grades.jsonl"
TASK_LOG = "task.log"
GRADE_LOG = "grade.log"
ARTIFACTS_DIR = "artifacts"
JUDGE_DIR = "judge"
LATEST_LINK = "latest"
RUN_MD = "run.md"
RUN_HTML = "run.html"
JUNIT_XML = "junit.xml"
TASK_HTML = "task.html"
TASK_JSON = "task.json"
VARIANT_MD = "variant.md"
VARIANT_HTML = "variant.html"
EXPERIMENT_JSON = "experiment.json"
VARIANT_JSON = "variant.json"
SUITE_JSON = "suite.json"

FILENAMES: frozenset[str] = frozenset(
    {PLAN_JSON, ROWS_JSONL, RUN_JSON, STREAM_JSONL, TRAJECTORY_JSON, EXECUTION_JSON, GRADES_JSONL, TASK_LOG, GRADE_LOG}
    | {RUN_MD, RUN_HTML, JUNIT_XML, TASK_HTML, TASK_JSON, VARIANT_MD, VARIANT_HTML}
    | {EXPERIMENT_JSON, VARIANT_JSON, SUITE_JSON}
)
"""Every run-directory file name. R02 reads it, so a rename cannot leave half the tree behind."""

REPORT_NAMES: frozenset[str] = frozenset({RUN_MD, RUN_HTML, JUNIT_XML})
"""The renderings `write_report` puts at the run's root."""

VARIANT_REPORT_NAMES: frozenset[str] = frozenset({VARIANT_MD, VARIANT_HTML})
"""The renderings `write_report` puts in a variant's folder."""

_ROOT_NAMES: frozenset[str] = frozenset(
    name.casefold() for name in REPORT_NAMES | {PLAN_JSON, ROWS_JSONL, RUN_JSON, EXPERIMENT_JSON}
)
"""The run-root files a variant folder must not be named as, casefolded: APFS and NTFS ignore case."""

_VARIANT_FILE_NAMES: frozenset[str] = frozenset(name.casefold() for name in VARIANT_REPORT_NAMES | {VARIANT_JSON})

_WINDOWS_DEVICES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul"} | {f"{port}{n}" for port in ("com", "lpt") for n in range(1, 10)}
)
"""The names Windows reserves for a device, with or without an extension, casefolded."""

_UNPORTABLE = re.compile(r'[\\:<>"|?*\x00-\x1f]')
"""A character that a Windows directory name cannot hold."""

_FILE_MODE = 0o644
"""The widest mode that is never group- or world-writable. The docker driver reads back as
another uid, so narrowing it breaks that read; the umask still narrows it further."""

_REPLICATE_DIGITS = 2
_REPLICATE_DEPTH = 3
"""``<variant>/<task>/<NN>`` at the least; a grouped task id adds segments in the middle."""

RUN_ID_FORMAT = "%Y-%m-%d_%H-%M-%S"
"""The run id, and the run directory's name, as a `strftime` format."""


_SHARING_TRIES = timing.SHARING_TRIES if os.name == "nt" else 1
"""How many times `_past_sharing` tries. A Windows scanner can hold a new file for a moment, and
the open or replace then fails with `PermissionError`; on POSIX that error is real."""


class RunStoreError(Exception):
    """A refusal by the store: an unplanned key, a missing plan, a changed plan."""


def write_text_atomic(path: Path, text: str, *, exclusive: bool = False) -> None:
    """Write ``text`` through a unique temp file and ``os.replace``.

    A plain write truncates first, so a crash mid-write leaves a half-file, and a truncated
    record reads as "not complete" — which makes a resume pay for the agent again. The temp
    name is unique per call and opened ``O_EXCL | O_NOFOLLOW``, so a planted symlink cannot
    redirect the write and a leftover from a hard kill is inert rather than a permanent refusal.
    With ``exclusive`` the temp file is published by ``os.link`` instead, which never replaces an
    existing ``path``: of two writers racing to create it, exactly one wins.

    Raises:
        FileExistsError: ``exclusive`` and ``path`` already exists; no temp file is left.
    """
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(tmp, flags, _FILE_MODE)
    try:
        handle = os.fdopen(descriptor, "w", encoding="utf-8")
    except BaseException:
        os.close(descriptor)
        with contextlib.suppress(OSError):
            os.unlink(tmp)  # noqa: PTH108 — the descriptor-level writer stays on one API
        raise
    try:
        with handle:
            handle.write(text)
        if exclusive:
            _publish_exclusively(tmp, path)
        else:
            _past_sharing(lambda: os.replace(tmp, path))  # noqa: PTH105 — the descriptor-level writer stays on one API
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)  # noqa: PTH108 — the descriptor-level writer stays on one API
        raise


def _publish_exclusively(tmp: Path, path: Path) -> None:
    """Move ``tmp`` onto ``path`` only if ``path`` does not exist.

    ``os.link`` does it in one step. A filesystem with no hard links (SMB, exFAT, many FUSE
    mounts) claims ``path`` with ``O_CREAT | O_EXCL`` and then replaces it, so a reader can see
    it empty for an instant.

    Raises:
        FileExistsError: ``path`` already exists.
    """
    try:
        os.link(tmp, path)
    except FileExistsError:
        raise
    except OSError:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), _FILE_MODE))
        _past_sharing(lambda: os.replace(tmp, path))  # noqa: PTH105 — the descriptor-level writer stays on one API
        return
    with contextlib.suppress(OSError):
        os.unlink(tmp)  # noqa: PTH108 — the descriptor-level writer stays on one API


def append_line_atomic(path: Path, line: str) -> None:
    """Append one ``\\n``-terminated line in a single write.

    ``O_APPEND`` makes the seek-to-end and the write one step, so two writers cannot interleave
    a line; the store's lock covers the rest. A short write raises; the bytes it did write stay
    as a fragment, which the next append's leading newline keeps apart and every reader skips.

    A file that does not end in a newline is a crash caught mid-append. The fragment is already
    lost; writing straight after it would glue this line onto it and lose this one too, so the
    payload opens with a newline and the fragment stays a fragment.
    """
    flags = os.O_APPEND | os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = _past_sharing(lambda: os.open(path, flags, _FILE_MODE))
    try:
        payload = f"{line}\n".encode()
        size = os.lseek(descriptor, 0, os.SEEK_END)
        if size:
            os.lseek(descriptor, size - 1, os.SEEK_SET)
            if os.read(descriptor, 1) != b"\n":
                payload = b"\n" + payload
        written = os.write(descriptor, payload)
        if written != len(payload):
            raise OSError(f"{path}: wrote {written} of {len(payload)} bytes")
    finally:
        os.close(descriptor)


class NoFollowFileHandler(logging.FileHandler):
    """A `FileHandler` that opens its file ``O_NOFOLLOW``: a planted log symlink is an error, not a target."""

    def _open(self) -> io.TextIOWrapper:
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        descriptor = _past_sharing(lambda: os.open(self.baseFilename, flags, _FILE_MODE))
        return os.fdopen(descriptor, "a", encoding=self.encoding)


def _past_sharing[T](operation: Callable[[], T]) -> T:
    """``operation()``, tried again after each `PermissionError` up to `_SHARING_TRIES` tries; the last error raises."""
    return past_sharing(operation, tries=_SHARING_TRIES, pause_seconds=timing.SHARING_PAUSE_SECONDS)


def run_id_at(moment: datetime) -> str:
    """The run id, and the run directory's name, for a run compiled at ``moment``, in ``moment``'s own zone."""
    return moment.strftime(RUN_ID_FORMAT)


def run_id_of(run_dir: Path) -> str | None:
    """``run_dir``'s name when it is a run id (`RUN_ID_FORMAT`, printed back unchanged), else ``None``.

    An unseeded stratified draw is seeded from the run id, so two runs into directories of the
    same name draw the same rows.
    """
    name = run_dir.name
    try:
        parsed = datetime.strptime(name, RUN_ID_FORMAT)  # noqa: DTZ007 — a name, no zone
    except ValueError:
        return None
    return name if parsed.strftime(RUN_ID_FORMAT) == name else None


def replicate_dir(run_dir: Path, key: ReplicateKey) -> Path:
    """``<run>/<variant>/<task>/<NN>/``. Two digits caps a task at 100 replicates.

    ``variant_id`` and ``task_id`` are unvalidated strings — a dataset row id becomes a task id
    — so the result is resolved and refused when it leaves the run directory. A ``/`` inside a
    task id is a grouping (dataset fan-out writes ``<task>/<row>``) and stays allowed; ``..`` is
    not, and neither is a ``/`` in a variant id: two keys must not address one directory, and
    ``("a/b", "c")`` and ``("a", "b/c")`` otherwise both name ``a/b/c``.
    """
    _refuse_traversal(key.task_id)
    directory = variant_dir(run_dir, key.variant_id) / key.task_id / f"{key.replicate:0{_REPLICATE_DIGITS}d}"
    if not resolved_path(directory).is_relative_to(resolved_path(run_dir)):
        raise RunStoreError(f"{key.variant_id}/{key.task_id} addresses a path outside the run directory")
    return directory


def key_of(run_dir: Path, directory: Path) -> ReplicateKey:
    """The key `replicate_dir` filed ``directory`` under in ``run_dir``: the first component is the
    variant, the last the replicate number, and everything between the task id.

    Both paths are resolved before they are compared.

    Raises:
        RunStoreError: ``directory`` is not ``<variant>/<task...>/<NN>`` below ``run_dir``.
    """
    resolved, root = resolved_path(directory), resolved_path(run_dir)
    parts = resolved.relative_to(root).parts if resolved.is_relative_to(root) else None
    if parts is None or len(parts) < _REPLICATE_DEPTH or not (parts[-1].isascii() and parts[-1].isdigit()):
        raise RunStoreError(f"{directory} is not a replicate directory of {run_dir} (<variant>/<task>/<NN>)")
    return ReplicateKey(variant_id=parts[0], task_id="/".join(parts[1:-1]), replicate=int(parts[-1]))


def is_run_root(path: Path) -> bool:
    """Whether ``path`` is a run directory's root (it holds ``plan.json``)."""
    return (path / PLAN_JSON).is_file()


def run_root_of(path: Path) -> Path | None:
    """The nearest of ``path`` and its parents that is a run root; ``None`` when none is."""
    return next((parent for parent in (path, *path.parents) if is_run_root(parent)), None)


def variant_dir(run_dir: Path, variant_id: str) -> Path:
    """``<run>/<variant>/``. A variant id that climbs, is empty or holds a separator is refused."""
    _refuse_variant_path(variant_id)
    directory = run_dir / variant_id
    if not resolved_path(directory).is_relative_to(resolved_path(run_dir)):
        raise RunStoreError(f"{variant_id} addresses a path outside the run directory")
    return directory


def suite_dir(run_dir: Path, variant_id: str, suite_id: str) -> Path:
    """``<run>/<variant>/<suite>/``, the folder of a suite's rows and its 0.12.7 ``suite.json``."""
    _refuse_traversal(suite_id)
    directory = variant_dir(run_dir, variant_id) / suite_id
    if not resolved_path(directory).is_relative_to(resolved_path(run_dir)):
        raise RunStoreError(f"{variant_id}/{suite_id} addresses a path outside the run directory")
    return directory


def refuse_reserved_names(plan: Plan) -> None:
    """Refuse a key that does not address one directory below the run (a task id that climbs, is
    absolute or has an empty segment, and a variant id that does or holds a separator), a variant
    id that names a run-root file, a task id that names a variant file or a suite file, and a
    variant id or task-id segment that not every host can hold as a directory, on every host
    (ADR 0004#ids-are-portable-names).

    Raises:
        RunStoreError: the first such id, by plan order.
    """
    for task_plan in plan.tasks:
        key = task_plan.key
        refuse_task_id(key.task_id)
        refuse_variant_id(key.variant_id)


def refuse_task_id(task_id: str) -> None:
    """Refuse a task id that climbs, is absolute, has an empty segment, names a variant or suite
    file, or holds a segment that not every host can hold as a directory.

    Raises:
        RunStoreError: the task id cannot name a directory in the run store.
    """
    _refuse_traversal(task_id)
    segments = task_id.split("/")
    if segments[0].casefold() in _VARIANT_FILE_NAMES:
        raise RunStoreError(f"task id {task_id!r} names a variant file; rename the task")
    if any(segment.casefold() == SUITE_JSON for segment in segments[1:]):
        raise RunStoreError(f"task id {task_id!r} names a suite file; rename the task")
    for segment in segments:
        _refuse_unportable(f"task id {task_id!r} segment" if len(segments) > 1 else "task id", segment)


def refuse_variant_id(variant_id: str) -> None:
    """Refuse a variant id that climbs, is empty, holds a separator, names a run-root file, or
    cannot be held as a directory on every host.

    Raises:
        RunStoreError: the variant id cannot name a directory in the run store.
    """
    _refuse_variant_path(variant_id)
    if variant_id.casefold() in _ROOT_NAMES:
        raise RunStoreError(f"variant id {variant_id!r} names a run file; rename the variant")
    _refuse_unportable("variant id", variant_id)


def _refuse_unportable(what: str, name: str) -> None:
    """Refuse a name that holds an `_UNPORTABLE` character, ends in ``.`` or a space, or is a
    Windows device name."""
    if _UNPORTABLE.search(name) or name.endswith((".", " ")) or name.split(".", 1)[0].casefold() in _WINDOWS_DEVICES:
        raise RunStoreError(f"{what} {name!r} is a name that not every host can hold as a directory; rename it")


def _refuse_variant_path(variant_id: str) -> None:
    """Refuse a variant id that climbs, is empty or holds a path separator."""
    _refuse_traversal(variant_id)
    if "/" in variant_id or "\\" in variant_id:
        raise RunStoreError(f"variant id {variant_id!r} cannot contain a path separator")


def _refuse_traversal(*parts: str) -> None:
    """Refuse a key component that climbs, is absolute, or is empty."""
    for part in parts:
        segments = part.replace("\\", "/").split("/")
        if not part or PurePosixPath(part).is_absolute() or any(segment in {"", "..", "."} for segment in segments):
            raise RunStoreError(f"{part!r} addresses a path outside the run directory")


def resolved_path(path: Path) -> Path:
    """The path with ``..`` and symlinks removed, whether or not it exists yet."""
    return Path(os.path.realpath(path))
