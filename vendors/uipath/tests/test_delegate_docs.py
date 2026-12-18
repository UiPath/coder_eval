"""The Delegate guide installs the SDK release the contract names."""

from __future__ import annotations

import re
from pathlib import Path

from coder_eval_uipath.delegate.contract import MINIMUM_SDK_VERSION


GUIDE = Path(__file__).resolve().parents[3] / "docs" / "agents" / "DELEGATE.md"

INSTALL = re.compile(r"npm install @uipath/delegate-sdk@(\S+)")


def test_the_guide_installs_the_sdk_release_the_contract_names() -> None:
    """A bump of `MINIMUM_SDK_VERSION` without the guide, or the reverse, fails here."""
    versions = INSTALL.findall(GUIDE.read_text(encoding="utf-8"))
    assert versions
    assert set(versions) == {MINIMUM_SDK_VERSION}
