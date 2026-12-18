"""The three lists of what a copy skips, declared once each.

`DEFAULT_IGNORE_PATTERNS` is the template copy's; `DEPENDENCY_TREES` the preserved workspace's;
`WORKSPACE_CAPTURE_IGNORE` the artifact capture's. They are separate because they answer
different questions — noise, dependencies, credentials — and a task may widen only the first.

The default set is a Python constant: one declaration, with no cache and no second copy.
"""

from __future__ import annotations

from collections.abc import Sequence
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from coder_eval.schema.inputs.ignore_patterns import normalize_ignore_pattern_entry


VENV_DIRNAME = ".venv"
"""The workspace-root tree `PythonEnvStep` builds."""

NODE_MODULES_DIRNAME = "node_modules"
"""The workspace-root tree `NodeEnvStep` installs into."""

NPM_PREFIX_SUBDIR = ".npm-prefix"
"""The workspace-root `NPM_CONFIG_PREFIX` a criterion command gets; grade output, never kept."""

DEFAULT_IGNORE_PATTERNS: frozenset[str] = frozenset(
    {
        VENV_DIRNAME,
        "venv",
        "ENV",
        "env",
        "virtualenv",
        ".git",
        ".svn",
        ".hg",
        "__pycache__",
        "*.pyc",
        "*.pyo",
        "*.pyd",
        ".pytest_cache",
        ".ruff_cache",
        "*.egg-info",
        ".eggs",
        "dist",
        "build",
        ".vscode",
        ".idea",
        "*.swp",
        "*.swo",
        "*~",
        ".DS_Store",
        "Thumbs.db",
        NODE_MODULES_DIRNAME,
        ".npm",
        "bower_components",
        ".coverage",
        "htmlcov",
        ".tox",
        ".nox",
        "*.so",
        "*.dylib",
        "*.dll",
        "cli_mocks",
        ".agents",
    }
)
"""What a template copy and a workspace listing skip unless the task says otherwise.

Read by `TemplateStep` and by the glob resolution in `env/paths.py`. A task widens or narrows it
through `sandbox.ignore_patterns`, never by editing this set.

`.agents` is the framework's own: Codex discovers a skill by scanning `.agents/skills/` upward
from the working directory, so the adapter copies the skill folders there before each turn —
inside the workspace — and a file criterion must not see them as the agent's work.
"""

DEPENDENCY_TREES: frozenset[str] = frozenset(
    {
        VENV_DIRNAME,
        "venv",
        NODE_MODULES_DIRNAME,
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        ".npm",
        NPM_PREFIX_SUBDIR,
        ".cache",
        ".agents",
    }
)
"""The dependency and cache trees a preserved workspace drops, and `.agents`, the Codex skill copies.

Read by `preserve`. A directory matches when its own name is one of these, at any depth; a file
of the same name is the agent's work and stays, and so does `.git`. A task cannot widen the set:
it keeps only the root trees the framework built: `.venv` when it declares `sandbox.python`,
`node_modules` when it declares node packages.
"""

_CREDENTIAL_STORES: tuple[str, ...] = (
    ".aws",
    ".ssh",
    ".gnupg",
    ".docker",
    ".azure",
    ".netrc",
    ".gitconfig",
)

_SHELL_DOTFILES: tuple[str, ...] = (".bashrc", ".bash_history", ".bash_logout", ".profile", ".wget-hsts")

WORKSPACE_CAPTURE_IGNORE: tuple[str, ...] = (
    *_CREDENTIAL_STORES,
    *sorted(DEPENDENCY_TREES),
    ".config",
    ".local",
    *_SHELL_DOTFILES,
)
"""What never leaves the environment with the captured artifacts.

The generic credential stores come first — a `working_dir` capture reads the image's own HOME,
so they are reachable — then `DEPENDENCY_TREES`, then build and shell noise. A harness's own
HOME folders and files are not here: their contracts name them, and the capture drops them through
`EnvSpec.capture_ignore`. Read by the `working_dir` capture only, not by the template copy: a
task may widen the ignore list, and widening it must not be able to pull `.ssh` into a run
directory.
"""


def effective_ignore_patterns(overrides: Sequence[str] = ()) -> frozenset[str]:
    """The default set with a task's overrides applied: a plain entry adds, ``!x`` removes.

    Raises:
        ValueError: an entry is empty, whitespace-only, or a bare ``"!"``.
    """
    patterns = set(DEFAULT_IGNORE_PATTERNS)
    for raw in overrides:
        entry = normalize_ignore_pattern_entry(raw)
        if entry.startswith("!"):
            patterns.discard(entry[1:])
        else:
            patterns.add(entry)
    return frozenset(patterns)


def should_ignore_path(rel: PurePosixPath, patterns: frozenset[str]) -> bool:
    """Whether a workspace-relative path is skipped: any pattern matching any part, or the whole.

    The whole-path arm is what lets a task write `docs/*.md`; the per-part arm is what lets
    `node_modules` skip a subtree wherever it sits. `fnmatchcase`, so `?` and `[abc]` mean what
    they mean everywhere else and the match never depends on the host filesystem's case rules.
    """
    text = rel.as_posix()
    return any(
        fnmatchcase(text, pattern) or any(fnmatchcase(part, pattern) for part in rel.parts) for pattern in patterns
    )
