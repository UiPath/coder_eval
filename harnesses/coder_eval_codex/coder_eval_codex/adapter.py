"""The Codex adapter: the openai-codex client in the replicate's adapter process (ADR 0021).

It imports the standard library, `openai_codex` and `coder_eval_adapter` only (R16), and reads
every value from the turn request that `coder_eval_codex.launch.build_launch` writes. Each turn
makes ``CODEX_HOME``, copies the offered skills, opens one client on the app-server, logs in with
the request's credential when it is set, opens or resumes the thread, and notifies the
thread-open response and then every notification. The host's stop sends the vendor's
``turn/interrupt``; a turn cancelled while it streams closes the client before the read is
cancelled. `prepare` tees the app-server's stderr as the SDK drains it.

A skill is copied, not linked, also because a workspace ``rglob`` does not go into a linked folder.
``NODE_OPTIONS=--preserve-symlinks-main`` beside a link is no cure: it also changes how node runs each
link of the agent's own projects, such as ``node_modules/.bin``, whose relative imports then fail.

Rationale: docs/adr/0018-the-other-harnesses.md#codex-s-interrupt-cooperative and
docs/adr/0018-the-other-harnesses.md#codex-skills-are-copies
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from openai_codex import AsyncCodex, AsyncThread, AsyncTurnHandle, CodexConfig
from openai_codex.api import ApprovalMode, ReasoningEffort, Sandbox  # pyright: ignore[reportPrivateImportUsage] — the pinned SDK imports ReasoningEffort into openai_codex.api without re-exporting it
from openai_codex.client import CodexClient

from coder_eval_adapter import base


THREAD_OPENED_METHOD = "thread_opened"
"""The ``methods`` key that names the method a thread-open response is notified under."""

SKILL_FILE = "SKILL.md"
"""What a skill folder holds; a folder without it offers no skill."""

_SDK_DRAIN = CodexClient._start_stderr_drain_thread  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001 — the pinned SDK drains its child's stderr here
"""The SDK's own drain, which `prepare` wraps; read at import, never replaced there."""


def serialise(notification: Any) -> dict[str, Any]:
    """One SDK notification as the JSON object a stored line carries, and a replay decodes.

    A generated payload is a pydantic model and dumps by field name; `UnknownNotification` is a
    dataclass, which is what a method this SDK release has no model for arrives as.
    """
    payload = notification.payload
    if hasattr(payload, "model_dump"):
        params = payload.model_dump(mode="json", warnings=False)
    else:
        params = dataclasses.asdict(payload)
    return {"method": notification.method, "params": params}


def teed_drain(stderr: base.Writer) -> Callable[[CodexClient], None]:
    """The SDK's drain over a `base.TeeDeque`, so each stderr line of the app-server is written as it comes."""

    def drain(client: CodexClient) -> None:
        client._stderr_lines = base.TeeDeque(client._stderr_lines, stderr)  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001 — the deque the pinned SDK quotes its errors from
        _SDK_DRAIN(client)

    return drain


def make_codex_home(home: str) -> None:
    """Create the ``CODEX_HOME`` the overlay names, which the app-server will not create; keep one that exists.

    Raises:
        RuntimeError: the directory could not be created, so no client could start.
    """
    try:
        Path(home).mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise RuntimeError(f"could not create CODEX_HOME at {home}: {error}") from error


def skill_folders(roots: Sequence[str]) -> list[tuple[str, str]]:
    """``(name, source)`` for each skill folder of each root, in order: the root itself when it is
    one, else each sub-folder that holds `SKILL_FILE`, by name. An absent root offers nothing.

    Raises:
        RuntimeError: a root is there but could not be listed.
    """
    found: list[tuple[str, str]] = []
    for root in roots:
        folder = Path(root)
        if not folder.is_dir():
            continue
        if (folder / SKILL_FILE).is_file():
            found.append((folder.name, root))
            continue
        try:
            entries = sorted(folder.iterdir())
        except OSError as error:
            raise RuntimeError(f"listing the staged skills in {root} failed: {error}") from error
        found += [(entry.name, str(entry)) for entry in entries if (entry / SKILL_FILE).is_file()]
    return found


def clear(place: Path) -> None:
    """Remove whatever is at ``place``: a link or a file is unlinked, never followed; a folder is removed whole.

    Raises:
        OSError: the entry could not be removed.
    """
    if place.is_symlink() or place.is_file():
        place.unlink()
    elif place.is_dir():
        shutil.rmtree(place)


def place_copy(source: str, place: Path) -> None:
    """Replace whatever is at ``place`` with a copy of the folder ``source``, links in it kept as links.

    Raises:
        OSError: the old entry could not be removed or the copy made.
    """
    clear(place)
    shutil.copytree(source, place, symlinks=True)


@dataclasses.dataclass(frozen=True, slots=True)
class Offered:
    """What one offer put in the workspace: the skill copies, and the folders it made, deepest first."""

    copies: tuple[Path, ...] = ()
    made: tuple[Path, ...] = ()


async def open_thread(client: AsyncCodex, data: Mapping[str, Any]) -> AsyncThread:
    """This turn's conversation, opened under the same options whether it is new or resumed.

    `thread/resume` takes every option `thread/start` does (`ThreadResumeParams`, 0.156.1), and a
    resume that sent none would drop the custom provider's registration, the pinned model and the
    system prompt if the app-server did not persist them.
    """
    options = dict(data["thread_options"])
    sandbox = Sandbox(options.pop("sandbox"))
    approval_mode = ApprovalMode(options.pop("approval_mode"))
    cwd = data["workspace_cwd"]
    if data["session"]:
        return await client.thread_resume(
            data["session"], cwd=cwd, sandbox=sandbox, approval_mode=approval_mode, **options
        )
    return await client.thread_start(cwd=cwd, sandbox=sandbox, approval_mode=approval_mode, **options)


class CodexAdapter(base.Adapter):
    """One Codex client per turn, on the app-server the turn request names."""

    def prepare(self) -> None:
        CodexClient._start_stderr_drain_thread = teed_drain(self.err)  # pyright: ignore[reportPrivateUsage, reportAttributeAccessIssue]  # noqa: SLF001 — see teed_drain

    async def run_turn(self, turn: base.Turn) -> None:
        data = turn.data
        make_codex_home(data["codex_home"])
        offered = self.offer_skills(data["skill_roots"], data["skills_target"])
        try:
            config = CodexConfig(
                launch_args_override=tuple(data["binary_argv"]),
                env=base.merged_env(turn, self.credentials),
                cwd=data["workspace_cwd"],
            )
            async with AsyncCodex(config) as client:
                await self.login(client, self.credentials.get(data["login_credential"]))
                self.store_thread_opens(client, turn.methods[THREAD_OPENED_METHOD])
                thread = await open_thread(client, data)
                effort = data["effort"]
                handle = await thread.turn(turn.prompt, effort=None if effort is None else ReasoningEffort(effort))
                await self.stream(turn, handle, client)
        finally:
            self.remove_skills(offered)

    def offer_skills(self, roots: Sequence[str], target: str) -> Offered:
        """Copy each skill folder to ``<target>/<name>``, where Codex discovers it; the first name wins.

        A shadowed folder is named in a diagnostic. Each copy replaces whatever the agent put
        there, so an edit of a copy lasts one turn. Returns what `remove_skills` takes away.

        Raises:
            RuntimeError: a listing, the target directory or a copy failed, so the turn would
                run without the skills it was staged with. What was placed is removed first.
        """
        sources: dict[str, str] = {}
        for name, source in skill_folders(roots):
            kept = sources.setdefault(name, source)
            if kept != source:
                self.diag(f"codex offers one skill per folder name; {kept} shadows {source}")
        if not sources:
            return Offered()
        folder = Path(target)
        made = tuple(path for path in (folder, *folder.parents) if not path.exists())
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise RuntimeError(f"creating {target} failed: {error}") from error
        copies: list[Path] = []
        for name, source in sources.items():
            copies.append(folder / name)
            try:
                place_copy(source, folder / name)
            except OSError as error:
                self.remove_skills(Offered(tuple(copies), made))
                raise RuntimeError(f"copying {source} into {target} failed: {error}") from error
        return Offered(tuple(copies), made)

    def remove_skills(self, offered: Offered) -> None:
        """Remove each copy, then each folder the offer made that is now empty. Never raises.

        A copy that cannot be removed is named in a diagnostic: the turn's own result stands,
        and the kept workspace drops ``.agents`` later.
        """
        for copy in offered.copies:
            try:
                clear(copy)
            except OSError as error:
                self.diag(f"removing the skill copy {copy} failed: {error}")
        for folder in offered.made:
            with contextlib.suppress(OSError):
                folder.rmdir()

    async def login(self, client: AsyncCodex, key: str | None) -> None:
        """Authenticate the app-server with the run's key, if there is one.

        Without it the binary falls back to whatever login its own HOME holds. A refusal is a
        diagnostic, and the turn proceeds on the key in the app-server's environment.
        """
        if not key:
            return
        try:
            await client.login_api_key(key)
        except Exception as error:  # noqa: BLE001 — a login the server refused is not a failed turn
            self.diag(f"codex login_api_key failed; the app-server falls back to env-based auth: {error}")

    def store_thread_opens(self, client: AsyncCodex, method: str) -> None:
        """Notify each ``thread/start`` and ``thread/resume`` response the client's own SDK client receives.

        The public calls keep only the thread id, but the response's ``model`` is the model the
        app-server applied. Each response is notified under ``method`` before the turn starts. The
        wrap lives as long as this client.
        """
        sdk = client._client  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001 — the pinned SDK keeps the response here
        for name in ("thread_start", "thread_resume"):
            call = getattr(sdk, name)

            async def stored(*args: Any, _call: Any = call, **kwargs: Any) -> Any:
                response = await _call(*args, **kwargs)
                self.notify({"method": method, "params": response.model_dump(mode="json", warnings=False)})
                return response

            setattr(sdk, name, stored)

    async def stream(self, turn: base.Turn, handle: AsyncTurnHandle, client: AsyncCodex) -> None:
        """Notify every notification of the turn, with a task beside it that interrupts on the host's stop.

        What the stream raised is raised. A cancel closes the client FIRST, then cancels and
        awaits the stream, whose read only the close wakes.
        """
        streaming = asyncio.create_task(self._pump(handle))
        stopping = asyncio.create_task(self._interrupt_on_stop(turn, handle))
        try:
            await asyncio.wait({streaming})
            streaming.result()
        finally:
            stopping.cancel()
            try:
                if not streaming.done():
                    await client.close()
            finally:
                streaming.cancel()
                await asyncio.gather(stopping, streaming, return_exceptions=True)

    async def _pump(self, handle: AsyncTurnHandle) -> None:
        async for notification in handle.stream():
            self.notify(serialise(notification))

    async def _interrupt_on_stop(self, turn: base.Turn, handle: AsyncTurnHandle) -> None:
        await turn.stop.wait()
        try:
            await handle.interrupt()
        except Exception as error:  # noqa: BLE001 — the host's interrupt budget ends a turn whose stop did not land
            self.diag(f"the vendor interrupt did not land: {error!r}")


ADAPTER = CodexAdapter
