"""The two derived version pins must equal ``pyproject.toml``'s version.

``pyproject.toml`` is the single version source; two files carry a *derived* pin of it, and
``make set-version`` (``tools/set_version.py``) bumps both with every other versioned file:

- ``action.yml``'s ``version:`` default: the composite action installs
  ``coder-eval==<that default>``.
- ``plugins/coder-eval/.claude-plugin/plugin.json``'s ``version``: the Claude Code plugin
  manifest.

The cases also hold the ``# <-- kept in sync`` anchor lines to the shape the setter matches.
`VERSION_PATTERN` (the setter's) admits only a final ``X.Y.Z``.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

from tools.set_version import VERSION_PATTERN


REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION_YML = REPO_ROOT / "action.yml"
PLUGIN_MANIFEST = REPO_ROOT / "plugins" / "coder-eval" / ".claude-plugin" / "plugin.json"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# Mirrors the anchor tools/set_version.py matches: indentation-tolerant, keyed on the
# unique trailing comment.
_PIN_PATTERN = re.compile(rf'^[ \t]*default: "(?P<version>{VERSION_PATTERN})"[ \t]+# <-- kept in sync', re.MULTILINE)

# Likewise for plugin.json: the setter matches a whole line of this shape,
# INCLUDING the trailing comma. A reformat that moves `version` to the last key of
# the object (no comma) or collapses the JSON onto one line makes the bump a silent
# no-op; asserting the shape here catches it on every commit.
_PLUGIN_PIN_PATTERN = re.compile(rf'^[ \t]*"version": "(?P<version>{VERSION_PATTERN})",[ \t]*$', re.MULTILINE)


def _project_version() -> str:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]


def test_action_version_pin_anchor_is_present_and_unique():
    """The setter is keyed on this anchor; a detached or duplicated one breaks it."""
    matches = _PIN_PATTERN.findall(ACTION_YML.read_text(encoding="utf-8"))
    assert len(matches) == 1, (
        f"expected exactly one '# <-- kept in sync' version pin in action.yml, found {len(matches)}; "
        "the setter's anchor is keyed on it"
    )


def test_action_version_pin_matches_pyproject_version():
    match = _PIN_PATTERN.search(ACTION_YML.read_text(encoding="utf-8"))
    assert match is not None, "version pin anchor missing from action.yml"
    pinned = match.group("version")
    expected = _project_version()
    assert pinned == expected, (
        f"action.yml pins coder-eval=={pinned} but pyproject.toml is {expected}. "
        f"Consumers of UiPath/coder_eval@v{expected} would install {pinned}. "
        "Run `make set-version V=<version>`."
    )


def test_plugin_manifest_version_pin_anchor_is_present_and_unique():
    """The setter is keyed on this line shape; a reformat makes the bump a no-op."""
    matches = _PLUGIN_PIN_PATTERN.findall(PLUGIN_MANIFEST.read_text(encoding="utf-8"))
    assert len(matches) == 1, (
        f'expected exactly one `"version": "X.Y.Z",` line (trailing comma included) in '
        f"{PLUGIN_MANIFEST.name}, found {len(matches)}; the setter's anchor is keyed on it, "
        "so keep `version` off the last line of the object"
    )


def test_plugin_manifest_version_matches_pyproject_version():
    # Read through json, not the anchor regex: the VALUE invariant must hold whatever
    # the formatting is. The anchor test above owns the formatting half.
    pinned = json.loads(PLUGIN_MANIFEST.read_text(encoding="utf-8"))["version"]
    expected = _project_version()
    assert pinned == expected, (
        f"{PLUGIN_MANIFEST.name} declares version {pinned} but pyproject.toml is {expected}. "
        "Claude Code keys plugin updates off this version, so a stale pin strands installed "
        "users on a cached copy. Run `make set-version V=<version>`."
    )


def test_every_versioned_file_agrees() -> None:
    """Every literal and every ``==`` pin between the nine packages equals ``pyproject.toml``."""
    from tools.set_version import check

    assert check() == []
