"""The container's filesystem, reached through the grader layer, and what a run changed in it.

Split from `env/docker.py` so the driver class stays about the container's lifecycle. Every read
here runs on the grader layer's own tools, never the image's, so nothing the agent did to its
`/bin` can answer for a grade. A captured `working_dir` tree is extracted through
the capture filter, and a `docker diff` is parsed with the framework's own paths masked.

Each function takes the driver's callables rather than the driver, so the split is a seam
and not a circular import.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import functools
import io
import os
import shlex
import signal
import stat
import tarfile
from collections.abc import Awaitable, Buffer, Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from coder_eval.env.docker_proc import DOCKER, Grader, await_exit, kill_client, repeatable
from coder_eval.env.host import host_inside, signal_group, spawn
from coder_eval.env.ignore import DEPENDENCY_TREES, WORKSPACE_CAPTURE_IGNORE, should_ignore_path
from coder_eval.env.protocol import DEVNULL, EnvError, Process, require_ok, why_failed
from coder_eval.schema.inputs.container_paths import CONTAINER_FRAMEWORK_DIR, CONTAINER_WORK_DIR
from coder_eval.schema.records.execution import CommandResult


Copier = Callable[[str, str], Awaitable[CommandResult]]
"""`docker cp <source> <destination>`, the only file path that does not go through a shell."""

EXIT_TRAILER = "ce-grader-exit:"
"""Printed after a newline at the very end of every read script's stdout, with no newline after
it, and followed by the script's own exit code. Without it the script never ran.
"""

CAPTURE_REAP_SECONDS = 5

_CAPTURE_IGNORE = frozenset(WORKSPACE_CAPTURE_IGNORE)


DIFF_MASK_PREFIXES = (
    CONTAINER_WORK_DIR,
    CONTAINER_FRAMEWORK_DIR,
    "/tmp",  # noqa: S108 reason: a container path the diff masks, not a host temp file docs/design/architecture.md#docker  # nosec B108
    "/var/tmp",  # noqa: S108 reason: a container path the diff masks, not a host temp file docs/design/architecture.md#docker  # nosec B108
    "/root/.cache",
    "/usr/sbin/docker-init",
)
"""What a clean run writes anyway: the two mount points, `--init`'s own binary, and the scratch
paths every toolchain touches. What survives the mask is what the agent changed on purpose."""


async def upload(
    grader: Grader,
    owner: Grader | None,
    copy: Copier,
    local: Path,
    remote: str,
    container: str,
    mode: int | None,
) -> None:
    """``docker cp`` in, which needs the destination's parent to exist and copies a directory's
    *contents* only through the ``/.`` form.

    With an ``owner`` (a grader that runs as uid 0), the upload is framework material, made root's
    (and chmodded, with a ``mode``) as uid 0, and a failure is an `EnvError`: ``docker cp`` keeps
    the host's uid, which a uid agent may share. Without one, owners stay as
    ``docker cp`` left them. A ``mode`` applies to the files; the directories then get 0755, so
    only their owner can add, remove or rename an entry and every user can list and enter them.

    Raises:
        EnvError: the parent could not be created, the copy failed, or the mode or owner could not
            be set.
    """
    is_dir = await asyncio.to_thread(local.is_dir)
    await make_dir(grader, remote if is_dir else str(PurePosixPath(remote).parent))
    source = f"{local.as_posix()}/." if is_dir else local.as_posix()
    require_ok(await copy(source, f"{container}:{remote}"), f"copy {local} into {container}:{remote}")
    quoted = shlex.quote(remote)
    chmod = (
        f"find {quoted} -type f -exec chmod {mode:04o} {{}} + && find {quoted} -type d -exec chmod 0755 {{}} + && "
        if mode is not None
        else ""
    )
    if owner is not None:
        require_ok(await owner(f"{chmod}chown -hR 0:0 {quoted}"), f"make {remote} root's")
    elif mode is not None:
        require_ok(await grader(chmod.removesuffix(" && ")), f"set mode {mode:04o} on {remote}")


async def make_dir(grader: Grader, path: str, *, roots: bool = False) -> None:
    """``mkdir -p`` of ``path``, checked; with ``roots``, ``path`` itself is then made root's, mode 0755,
    whoever owned it before (an image may ship it).

    Raises:
        EnvError: the directory could not be created or owned, or the script did not run.
    """
    quoted = shlex.quote(path)
    owned = f" && chown 0:0 {quoted} && chmod 0755 {quoted}" if roots else ""
    require_ok(await grader(f"mkdir -p {quoted}{owned}"), f"create {path}")


async def hand_off(agent: Grader, staged: str, remote: str) -> None:
    """Copy a staged file or tree to ``remote`` as the agent, so the write has only the agent's
    rights wherever a link it planted points.

    Raises:
        EnvError: the agent's copy failed.
    """
    source, target = shlex.quote(staged), shlex.quote(remote)
    parent = shlex.quote(str(PurePosixPath(remote).parent))
    tree = f"mkdir -p {target} && cp -R {source}/. {target}"
    single = f"mkdir -p {parent} && cp {source} {target}"
    require_ok(await agent(f"if [ -d {source} ]; then {tree}; else {single}; fi"), f"hand {remote} to the agent")


async def download(grader: Grader, copy: Copier, remote: str, local: Path, container: str) -> None:
    """A file or a tree out. A directory's CONTENTS land in ``local``, as `docker cp` does."""
    if await is_directory(grader, remote):
        await asyncio.to_thread(lambda: local.mkdir(parents=True, exist_ok=True))
        source = f"{container}:{remote}/."
    else:
        await asyncio.to_thread(lambda: local.parent.mkdir(parents=True, exist_ok=True))
        source = f"{container}:{remote}"
    require_ok(await copy(source, local.as_posix()), f"copy {container}:{remote} to {local}")


async def _ran(grader: Grader, script: str, what: str) -> tuple[int, str]:
    """``script``'s own exit code and its stdout, the trailer removed.

    Raises:
        EnvError: the docker exec did not run the script (no trailer).
    """
    result = await grader(f"( {script} ); printf '\\n{EXIT_TRAILER}%d' $?")
    body, found, code = result.stdout.rpartition(f"\n{EXIT_TRAILER}")
    if not found or not code.isdigit():
        raise EnvError(f"the grader could not {what}: {why_failed(result)}")
    return int(code), body


def _yes_or_no(code: int, what: str) -> bool:
    """A `test`'s answer: 0 is yes, 1 is no.

    Raises:
        EnvError: any other code, which is not an answer.
    """
    if code not in (0, 1):
        raise EnvError(f"the grader could not {what}: the test exited {code}")
    return code == 0


async def is_directory(grader: Grader, path: str) -> bool:
    code, _ = await _ran(grader, f"[ -d {shlex.quote(path)} ]", f"test {path}")
    return _yes_or_no(code, f"test {path}")


async def read(grader: Grader, path: str) -> bytes:
    """One file's bytes.

    Through ``base64``: the client's stdout is decoded text, so `cat` of a PNG or of latin-1
    bytes came back as U+FFFD and re-encoded to something the file never held, while the local
    driver returned what was there. Still the grader's own tools, so a forged `cat` cannot answer.

    Raises:
        IsADirectoryError, FileNotFoundError: as the local driver raises them. A FIFO, socket or
            device, even behind a link, is `FileNotFoundError`: `base64` would block on it.
        EnvError: the grader did not run the script, ``base64`` failed after the probe passed,
            or the reply was not the encoding it has to be.
    """
    quoted = shlex.quote(path)
    probe = f"if [ -d {quoted} ]; then exit 3; elif [ ! -f {quoted} ] || [ ! -r {quoted} ]; then exit 4; fi"
    code, body = await _ran(grader, f"{probe}; base64 {quoted}", f"read {path}")
    if code == 3:
        raise IsADirectoryError(path)
    if code == 4:
        raise FileNotFoundError(path)
    if code != 0:
        raise EnvError(f"could not read {path} from the container: base64 exited {code}")
    try:
        return base64.b64decode("".join(body.split()), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise EnvError(f"could not decode {path} from the container: {exc}") from exc


async def walk(grader: Grader, root: str) -> list[str]:
    """Every file and symlink under ``root``, sorted and relative — a link is never followed.

    ``-print0``, not ``-print``: a newline is a legal character in a filename, and an agent that
    creates ``a\\netc/passwd`` would otherwise hand a checker two paths where there is one. The
    NUL separator is the only one a filename cannot contain. ``find`` exits 1 on an absent
    ``root`` (empty) and on a directory the agent made unreadable (its partial list is the answer).

    Raises:
        EnvError: the script did not run, or ``find`` exited with a code other than 0 or 1.
    """
    code, body = await _ran(grader, rf"find {shlex.quote(root)} \( -type f -o -type l \) -print0", f"walk {root}")
    if code not in (0, 1):
        raise EnvError(f"the grader could not walk {root}: find exited {code}")
    prefix = root.rstrip("/") + "/"
    found = (entry for entry in body.split("\0") if entry.startswith(prefix))
    return sorted(entry.removeprefix(prefix) for entry in found)


async def exists(grader: Grader, path: str) -> bool:
    code, _ = await _ran(grader, f"test -e {shlex.quote(path)}", f"test {path}")
    return _yes_or_no(code, f"test {path}")


async def realpath(grader: Grader, path: str) -> str:
    """``path`` with every link resolved.

    Raises:
        FileNotFoundError: nothing resolved the path: ``readlink -f`` exited non-zero or printed
            nothing, as busybox does for a link chain past its depth that the kernel still follows.
        EnvError: the script did not run.
    """
    code, body = await _ran(grader, f"readlink -f {shlex.quote(path)}", f"resolve {path}")
    resolved = body.strip()
    if code != 0 or not resolved:
        raise FileNotFoundError(path)
    return resolved


async def remove(grader: Grader, path: str) -> None:
    """Remove a file or a tree. A path that is not there is not an error. A removal that failed
    runs once more.

    Raises:
        EnvError: ``rm -rf`` failed twice, so some of the path is still there.
    """
    require_ok(await repeatable(grader, f"rm -rf {shlex.quote(path)}", what=f"remove {path}"), f"remove {path}")


def capture_member(member: tarfile.TarInfo, dest: str, *, ignore: frozenset[str]) -> tarfile.TarInfo | None:
    """The member a capture writes, or ``None`` for one it never writes.

    Dropped: an ``ignore`` name at any depth (a file named like a dependency tree is kept), a hard
    link to one or to anything not written, and anything that is not a file, a directory, a
    symlink or a hard link. The rest goes through `tarfile.tar_filter`, and a directory gets
    ``u+rwx`` so the host copy stays readable and removable. A symlink keeps its target, as
    `docker cp` kept it; a hard link must stay inside ``dest``.

    Raises:
        tarfile.FilterError: the member's own path, or a hard link's target, leaves ``dest``.
    """
    if _dropped(PurePosixPath(member.name), is_dir=member.isdir(), ignore=ignore):
        return None
    if member.islnk() and _dropped(PurePosixPath(member.linkname), is_dir=False, ignore=ignore):
        return None
    if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
        return None
    if member.islnk():
        _require_inside(member, dest)
        if not (Path(dest) / member.linkname).exists(follow_symlinks=False):
            return None
    kept = tarfile.tar_filter(member, dest)
    return kept.replace(mode=kept.mode | stat.S_IRWXU, deep=False) if kept.isdir() else kept


def _dropped(path: PurePosixPath, *, is_dir: bool, ignore: frozenset[str]) -> bool:
    """Whether the capture never writes ``path``: an ``ignore`` name at any depth,
    except a file that is only named like a dependency tree: that is the agent's own work."""
    if not should_ignore_path(path, ignore):
        return False
    under_ignored = path.parent != PurePosixPath() and should_ignore_path(path.parent, ignore)
    return is_dir or under_ignored or path.name not in DEPENDENCY_TREES


def _require_inside(link: tarfile.TarInfo, dest: str) -> None:
    """The hard-link half of `tarfile.data_filter`, which `tar_filter` does not apply."""
    root = Path(dest).resolve()
    target = (root / link.linkname).resolve()
    if Path(link.linkname).is_absolute() or not host_inside(target, root):
        raise tarfile.LinkOutsideDestinationError(link, str(target))


async def capture_tree(
    container: str,
    remote: str,
    local: Path,
    *,
    env: Mapping[str, str],
    timeout_seconds: float,
    extra_ignore: frozenset[str],
) -> None:
    """Stream ``remote``'s contents out of ``container`` into ``local``, member by member, through
    `capture_member` over `WORKSPACE_CAPTURE_IGNORE` and ``extra_ignore``, so nothing it drops is
    ever written. A timeout or a cancel kills the client, which ends the extraction thread; the
    thread is awaited before this returns or raises.

    Raises:
        EnvError: the client could not start, did not finish in time, exited non-zero, or the
            archive could not be extracted.
    """
    argv = [DOCKER, "cp", f"{container}:{remote}/.", "-"]
    ignore = _CAPTURE_IGNORE | extra_ignore
    client = Process(await spawn(argv, cwd=None, env=env, stdin=DEVNULL))
    errors = asyncio.create_task(client.stderr.read())
    stream = _BlockingStream(client.stdout, asyncio.get_running_loop())
    extract = asyncio.create_task(asyncio.to_thread(_extract, stream, local, ignore))
    finished: set[asyncio.Task[None]] = set()
    try:
        finished, _ = await asyncio.wait({extract}, timeout=timeout_seconds)
    finally:
        await _settle_capture(client, extract, errors)
    failure = extract.exception()
    if not finished:
        raise EnvError(f"could not capture {container}:{remote}: timed out after {timeout_seconds}s")
    if failure is None and client.returncode == 0:
        return
    stderr = errors.result().decode(errors="replace").strip() if errors.done() and not errors.cancelled() else ""
    why = stderr or (str(failure) if failure is not None else f"exit {client.returncode}")
    raise EnvError(f"could not capture {container}:{remote}: {why}") from failure


async def _settle_capture(client: Process, extract: asyncio.Task[None], errors: asyncio.Task[bytes]) -> None:
    """Kill the client unless the extraction ended cleanly, then wait for the thread and the client."""
    if not extract.done() or extract.exception() is not None:
        await _kill_capture_client(client)
    await asyncio.wait({extract})
    await await_exit(client, CAPTURE_REAP_SECONDS)
    if client.returncode is None:
        await _kill_capture_client(client)
    await asyncio.wait({errors}, timeout=CAPTURE_REAP_SECONDS)
    errors.cancel()


async def _kill_capture_client(client: Process) -> None:
    """Kill the client's group while its handle proves the group is ours, so no child of it holds
    the pipe the extraction reads."""
    if client.returncode is None:
        signal_group(client.pid, signal.SIGKILL)  # pyright: ignore[reportAttributeAccessIssue] — the docker driver needs a POSIX host (ADR 0010#docker-needs-a-posix)
    await kill_client(client)


class _UserOwnedTarFile(tarfile.TarFile):
    """Extracts as the invoking user, as `docker cp` writes, even when that user is root."""

    def chown(
        self,
        tarinfo: tarfile.TarInfo,  # noqa: ARG002 — tarfile's shape; nothing is chowned
        targetpath: str | bytes | os.PathLike[str] | os.PathLike[bytes],  # noqa: ARG002 — as above
        numeric_owner: bool,  # noqa: ARG002 — as above
    ) -> None:
        return


class _BlockingStream(io.RawIOBase):
    """A blocking view of an asyncio stream, for `tarfile` in a worker thread."""

    def __init__(self, stream: asyncio.StreamReader, loop: asyncio.AbstractEventLoop) -> None:
        self._stream, self._loop = stream, loop

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        view = memoryview(buffer).cast("B")
        data = asyncio.run_coroutine_threadsafe(self._stream.read(len(view)), self._loop).result()
        view[: len(data)] = data
        return len(data)


def _extract(stream: io.RawIOBase, local: Path, ignore: frozenset[str]) -> None:
    with _UserOwnedTarFile.open(fileobj=io.BufferedReader(stream, 1 << 20), mode="r|") as archive:
        archive.extractall(local, filter=functools.partial(capture_member, ignore=ignore))  # noqa: S202 reason: every member passes capture_member, which applies tar_filter docs/design/architecture.md#docker  # nosec B202


def diff_paths(output: str) -> list[str]:
    """The paths of a `docker diff`, dropping its ``A``/``C``/``D`` marker."""
    return [line.split(" ", 1)[1] for line in output.splitlines() if len(line) > 2 and line[1] == " "]


def is_masked(path: str, prefixes: Sequence[str]) -> bool:
    """Whether a changed path is the framework's own work rather than the agent's.

    Three ways: the path *is* a masked one, it is *under* one, or it is an *ancestor* of one.
    The third is what keeps a clean run's diff empty — `docker diff` reports ``C /usr`` merely
    because `--init` added ``/usr/sbin/docker-init``, and a bare ancestor names no file anyway.
    The specific change under it still surfaces: ``/usr/local/bin/x`` is not an ancestor of
    anything masked.
    """
    return any(
        path == prefix or path.startswith(prefix.rstrip("/") + "/") or prefix.startswith(path.rstrip("/") + "/")
        for prefix in prefixes
    )


def changed_paths(result: CommandResult, mounted: Sequence[str]) -> list[str] | None:
    """The paths of a `docker diff` outside the framework's own and ``mounted``, or ``None`` when it cannot tell."""
    if result.exit_code != 0:
        return None
    masked = [*DIFF_MASK_PREFIXES, *mounted]
    return sorted({path for path in diff_paths(result.stdout) if not is_masked(path, masked)})
