"""The agent's HOME: the listed HOME files and the profiles under an isolated driver, the host's
own HOME under tempdir.

A *copy*, never a mount: a mount puts a host directory inside the container and lets
the agent write back to it. Which files travel is the caller's list, `harness/launch.py::home_copies`
over the running harness's contract; this layer names no harness. tempdir has no isolation,
so its agent runs as the user runs the CLI: HOME is the host's, and only a login-shell harness
on a POSIX host gets a generated profile dir that keeps the mock PATH.
"""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from coder_eval.env import host
from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.protocol import Environment, stage_tree, staging_dir
from coder_eval.schema.inputs.container_paths import CONTAINER_HOME


@dataclass(frozen=True)
class HomeStep:
    """Put HOME where the agent runs: the host's own on a local environment, else the listed files.

    ``copies`` holds HOME-relative POSIX paths, each one copied from ``host_home`` when it is a file
    there; a local environment ignores it.
    """

    host_home: Path
    copies: tuple[str, ...] = ()

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        if env.capabilities.isolation == "none":
            build.home = str(self.host_home)
            if build.path_prepend and host.POSIX:
                target = Path(f"{build.scratch}/{LOGIN_SHELL_SUBDIR}")
                original_zdotdir = env.spec.environ.get("ZDOTDIR") or build.home
                await asyncio.to_thread(
                    _write_login_shell_home,
                    target,
                    build.path_prepend,
                    original_home=build.home,
                    original_zdotdir=original_zdotdir,
                )
                build.login_shell_home = str(target)
            return
        staged = Path(await asyncio.to_thread(_materialise, self.host_home, self.copies, build.path_prepend))
        build.home = CONTAINER_HOME
        # Merged, alone among the steps: under docker this is the image's own `/root`, which has
        # its profiles and its dotfiles, and the copy adds to them rather than replacing them.
        await stage_tree(env, staged, CONTAINER_HOME, replace=False)


def _materialise(host_home: Path, copies: Sequence[str], path_prepend: Sequence[str]) -> str:
    """Build the HOME tree on the host: each listed file that is a file, then the profiles.

    An absent file is skipped rather than refused: a host whose CLI never ran has none, and a
    macOS host can keep a login in the keychain. A linked file is copied as its content.
    """
    with staging_dir("coder_eval_home_") as staged:
        for relative in copies:
            _copy_file(host_home / relative, staged / relative)
        if path_prepend:
            _write_profiles(staged, path_prepend)
        return str(staged)


def _copy_file(source: Path, target: Path) -> None:
    """Copy one login file, when it is a file; one that vanishes meanwhile is absent."""
    if not source.is_file():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        shutil.copy2(source, target)


EXPORTING_PROFILES = (".profile", ".bashrc")
"""The files that export the prepend themselves: the POSIX one and bash's interactive one."""

SOURCING_PROFILES = (".bash_profile", ".zprofile")
"""The login-shell files, which source `.profile` rather than repeating its line.

A login shell re-sources the system profile chain and resets `PATH`, and it reads the per-user
files AFTER that chain — so an agent that issues every command through one, as Codex does, finds
the mocks only because these exist. `.bash_profile` is what `bash -l` reads, and
`bash` then stops looking, so `.profile` alone is not enough; `.zprofile` is zsh's, read after
`/etc/zprofile`'s own path_helper.
"""


def _write_profiles(staged: Path, path_prepend: Sequence[str]) -> None:
    """The four dotfiles that put the build's PATH prepend in front, whichever shell reads one.

    Which file a shell reads depends on the shell and on whether it is a login shell, and an
    agent that spawns any of them must find the same mocks a criterion does.

    The prepend is quoted, `$PATH` is not. These directories are paths, not shell: a workspace
    whose path holds a space or a `$` — a `mock_path_dirs` entry resolves under one — would
    otherwise split or expand here, and the agent would silently not find the mocks at all.
    """
    exported = f"{_path_export(path_prepend)}\n"
    for name in EXPORTING_PROFILES:
        (staged / name).write_text(exported, encoding="utf-8")
    sourced = '. "$HOME/.profile"\n'
    for name in SOURCING_PROFILES:
        (staged / name).write_text(sourced, encoding="utf-8")


def _path_export(path_prepend: Sequence[str]) -> str:
    """The one line that puts the prepend in front: the directories quoted, `$PATH` not."""
    return f'export PATH={shlex.quote(":".join(path_prepend))}:"$PATH"'


LOGIN_SHELL_SUBDIR = "login-shell"

LOGIN_PROFILES = (".bash_profile", ".profile", ".zshenv", ".zprofile", ".zshrc")
"""What a login shell reads: `bash -l` the first, sh the second, zsh the last three."""

ZSH_LOGIN_PROFILES = frozenset({".zshenv", ".zprofile", ".zshrc"})
"""zsh reads every one of its files, so each sources its exact counterpart, not a chain."""


def login_profile_content(
    name: str, *, original_home: str, original_zdotdir: str, generated_home: str, export_line: str
) -> str:
    """One generated profile: restore the original HOME, source the user's counterpart, re-prepend.

    HOME points at the generated dir only so the shell selects this file; the first line exports
    the original back. `.bash_profile` mimics bash's first-found chain, `.profile` sources only
    `.profile` (bashisms), and `.zshenv` re-pins `ZDOTDIR` after the user's own file ran. An
    empty ``original_home`` gives only the prepend.
    """
    lines = ["# Generated by coder_eval: restores the mock PATH a login shell resets."]
    if original_home:
        lines.append(f"export HOME={shlex.quote(original_home)}")
    if name in ZSH_LOGIN_PROFILES:
        if original_zdotdir:
            zdotdir = shlex.quote(original_zdotdir)
            lines += [f"if [ -r {zdotdir}/{name} ]; then . {zdotdir}/{name}", "fi"]
        if name == ".zshenv" and generated_home:
            lines.append(f"export ZDOTDIR={shlex.quote(generated_home)}")
    elif original_home:
        home = shlex.quote(original_home)
        if name == ".bash_profile":
            lines += [
                f"if [ -r {home}/.bash_profile ]; then . {home}/.bash_profile",
                f"elif [ -r {home}/.bash_login ]; then . {home}/.bash_login",
                f"elif [ -r {home}/.profile ]; then . {home}/.profile",
                "fi",
            ]
        else:
            lines += [f"if [ -r {home}/.profile ]; then . {home}/.profile", "fi"]
    lines.append(export_line)
    return "\n".join(lines) + "\n"


def _write_login_shell_home(
    target: Path, path_prepend: Sequence[str], *, original_home: str, original_zdotdir: str
) -> None:
    """Write the five login profiles into ``target``, LF-only on every host."""
    target.mkdir(parents=True, exist_ok=True)
    export_line = _path_export(path_prepend)
    for name in LOGIN_PROFILES:
        content = login_profile_content(
            name,
            original_home=original_home,
            original_zdotdir=original_zdotdir,
            generated_home=str(target),
            export_line=export_line,
        )
        (target / name).write_text(content, encoding="utf-8", newline="\n")
