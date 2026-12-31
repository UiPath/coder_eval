"""The container-side paths the framework owns, the ``$REFERENCE_DIR`` token, and the refused ``$TASK_DIR``.

A dependency-free leaf: a task YAML addresses the reference from a criterion path field through
``$REFERENCE_DIR``, and a ``driver: docker`` container mounts each framework directory at one of
the ``CONTAINER_*`` paths. ``$TASK_DIR`` names nothing; `plan` refuses a task that reads it.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path, PurePath


TASK_DIR_TOKEN = "$TASK_DIR"  # noqa: S105 — a path token, not a credential
"""A token that no environment sets; `plan` refuses a task that reads it."""
REFERENCE_DIR_TOKEN = "$REFERENCE_DIR"  # noqa: S105 — a path token, not a credential


def path_uses_token(path: str, token: str) -> bool:
    """Whether ``path`` addresses ``token``, bare or braced: the token, or the token plus a separator."""
    return _after_token(path, token) is not None


def _after_token(path: str, token: str) -> str | None:
    """The rest of ``path`` after a leading ``token`` (``$X`` or ``${X}``), else ``None``.

    The separator is what keeps ``$REFERENCE_DIRECTORY`` from matching ``$REFERENCE_DIR``.
    """
    for spelling in (token, "${" + token.removeprefix("$") + "}"):
        if path == spelling:
            return ""
        if path.startswith(spelling) and path[len(spelling)] in "/\\":
            return path[len(spelling) :]
    return None


def require_bare_tokens(path: str, field: str) -> None:
    """Refuse a path field that spells ``$REFERENCE_DIR`` in the shell's brace form.

    A path field is not a shell word, so it takes one spelling: the bare one.

    Raises:
        ValueError: ``path`` holds ``${REFERENCE_DIR}``; the message names the bare form.
    """
    braced = "${" + REFERENCE_DIR_TOKEN.removeprefix("$") + "}"
    if braced in path:
        raise ValueError(f"{field} {path!r} spells {braced}; a path field takes the bare form {REFERENCE_DIR_TOKEN}/…")


def resolve_host_path(path: str, reference_dir: Path | None) -> Path | None:
    """A ``$REFERENCE_DIR/…`` entry as a host path, else ``None``.

    With no reference it resolves to a path that does not exist, so the caller records a missing
    file rather than falling through to the workspace. The path may traverse out of the
    reference: a task YAML is a trusted artifact that can run arbitrary commands already, and
    sharing a rubric one level up is common.
    """
    rest = _after_token(path, REFERENCE_DIR_TOKEN)
    if rest is None:
        return None
    if reference_dir is None:
        return Path(path)
    rest = rest.lstrip("/\\")
    return (reference_dir / rest).resolve() if rest else reference_dir.resolve()


def host_paths(entries: Iterable[str], reference_dir: Path | None) -> tuple[Path, ...]:
    """The host path of each ``$REFERENCE_DIR/…`` entry (`resolve_host_path`); a workspace path has none."""
    return tuple(found for entry in entries if (found := resolve_host_path(entry, reference_dir)) is not None)


def command_uses_token(command: str, token: str) -> bool:
    """Whether a shell ``command`` reads ``token`` as a variable, in either spelling.

    Both ``"$REFERENCE_DIR"`` and ``"${REFERENCE_DIR}"`` count, and a longer name that starts
    with the token (``$REFERENCE_DIRECTORY``) does not.
    """
    name = token.lstrip("$")
    if "${" + name + "}" in command:
        return True
    plain = "$" + name
    index = 0
    while (index := command.find(plain, index)) != -1:
        after = index + len(plain)
        if after >= len(command) or not (command[after].isalnum() or command[after] == "_"):
            return True
        index = after
    return False


CONTAINER_WORK_DIR = "/work"
"""Where the agent's workspace is bind-mounted under ``driver: docker``."""

CONTAINER_HOME = "/root"
"""Where a container's HOME is: the image's own `/root`. The tree is uploaded into it, `HOME`
itself is never overridden, and a uid agent is handed the whole directory. An
``extra_mounts`` destination reads ``~`` and ``$HOME`` as this path."""

CONTAINER_FRAMEWORK_DIR = "/opt/coder-eval"
"""The root of everything the framework owns inside the container.

Reserved whole, not path by path: a ``working_dir`` or an ``extra_mounts`` destination
anywhere under it would put the staged material back in the agent's reach, which is the
one thing the scratch directory exists to prevent (arch#rule-grading-material-never)."""

CONTAINER_SCRATCH_DIR = f"{CONTAINER_FRAMEWORK_DIR}/scratch"
"""The environment's own directory in the container's writable layer.

Everything the framework stages lives under it and nothing under the workspace, so no staged
file can be mistaken for the agent's work: the reference copy, and the recorder shims and their
log."""

CONTAINER_SKILLS_DIR = f"{CONTAINER_FRAMEWORK_DIR}/skills"
"""Where the run's read-only skill trees are mounted under ``driver: docker``."""

CONTAINER_ADAPTER_DIR = f"{CONTAINER_FRAMEWORK_DIR}/adapter"
"""Where the adapter's two read-only files are mounted under ``driver: docker``."""

CONTAINER_VENDOR_DIR = f"{CONTAINER_FRAMEWORK_DIR}/vendor"
"""Where a harness's read-only vendor directory is mounted under ``driver: docker``."""


def vendor_mount_point(vendor_dir: PurePath) -> str:
    """Where ``vendor_dir`` is mounted in the container: the one place the mount point is spelled.

    The basename is kept, because Node resolves a sibling package only through a directory named
    ``node_modules``.
    """
    return f"{CONTAINER_VENDOR_DIR}/{vendor_dir.name}"


CONTAINER_KIT_PYTHON = f"{CONTAINER_FRAMEWORK_DIR}/python/bin/python3"
"""The image kit's interpreter, which runs an adapter under ``driver: docker``."""

CONTAINER_KIT_SITE_PACKAGES = f"{CONTAINER_FRAMEWORK_DIR}/site-packages"
"""The image kit's directory of vendor SDKs, which an adapter imports from."""

AGENT_TASK_DIR = f"{CONTAINER_FRAMEWORK_DIR}/harbor-task"
"""Where a Harbor export bakes the agent-phase task, its identity experiment, its plugins and its templates."""

AGENT_TASK_YAML = f"{AGENT_TASK_DIR}/task.yaml"
AGENT_EXPERIMENT_YAML = f"{AGENT_TASK_DIR}/experiment.yaml"

CONTAINER_GRADER_DIR = f"{CONTAINER_FRAMEWORK_DIR}/grader"
"""Where the read-only busybox layer is mounted: the toolset a grade runs on, whatever the
agent did to the image's own."""

REFERENCES_SUBDIR = "references"
"""The staged name, declared once. `RESERVED_CONTAINER_DIRS` below refuses a `working_dir` or an
`extra_mounts` destination that would shadow it, and `env` stages to it -- so they have to be the
same string. Spelled apart, a rename leaves the guard protecting a path nobody uses."""

REFERENCE_DIR_VAR = "REFERENCE_DIR"
"""What a criterion reads the staged reference as."""

PLUGIN_DIRS_VAR = "PLUGIN_DIRS"
"""What a criterion reads the staged plugin folders as: the grade environment's paths, joined by its
PATH separator."""

IMAGE_VERSIONS_PATH = "/etc/coder-eval/image-versions.json"
"""Where an image may write, at build time, a flat JSON object of name to version for its baked-in
tools (ADR 0028#image-declares-its-baked)."""

CONTAINER_REFERENCE_DIR = f"{CONTAINER_SCRATCH_DIR}/{REFERENCES_SUBDIR}"
"""The per-run private copy of ``task.reference.directory``, exposed to criteria as
``REFERENCE_DIR``."""

RESERVED_CONTAINER_DIRS = frozenset(
    {
        "/",
        CONTAINER_WORK_DIR,
        CONTAINER_FRAMEWORK_DIR,
        CONTAINER_SCRATCH_DIR,
        CONTAINER_GRADER_DIR,
        CONTAINER_REFERENCE_DIR,
    }
)
"""The paths a task's working directory must never collide with, with or without a subtree."""


def is_reserved_container_path(path: str) -> bool:
    """Whether ``path`` is a reserved framework directory, or sits inside one.

    ``/`` is reserved as itself only: every absolute path is under it.
    """
    norm = path.rstrip("/") or "/"
    if norm in RESERVED_CONTAINER_DIRS:
        return True
    return norm.startswith(tuple(f"{d}/" for d in RESERVED_CONTAINER_DIRS if d != "/"))


def needs_staged_reference(field: str) -> str:
    """The `end_of_dialog_only` reason of a check that reads ``$REFERENCE_DIR`` in the environment."""
    return f"`{field}` needs the grading material ({REFERENCE_DIR_TOKEN}), which is not staged between turns"
