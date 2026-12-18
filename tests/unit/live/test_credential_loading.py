"""`tests/live` is inside ``testpaths``, so every unit run imports its conftest.

pytest deselects by marker only after it has imported a module, so anything the live conftest
does at import time happens in `make test` and `make verify` too. A `load_dotenv` there put every
key in `.env` — the Claude token, the Azure key, the Codex key — into the whole unit suite's
`os.environ`, where the xdist workers and everything they spawn inherited it and a local run
stopped reproducing CI. The credential check is what reads `.env` now, and this pins that.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import dotenv
import pytest


REPO = Path(__file__).resolve().parents[3]
LIVE_CONFTEST = REPO / "tests" / "live" / "harness" / "conftest.py"


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every ``.env`` a freshly imported module asks for, with none of them actually read."""
    asked: list[Path] = []
    monkeypatch.setattr(dotenv, "load_dotenv", lambda path=None, **_: asked.append(Path(str(path))) is None)
    return asked


@pytest.fixture
def fresh() -> Iterator[Callable[[str], ModuleType]]:
    """Another copy of the live conftest, under its own name so the session's copy is untouched."""
    names: list[str] = []

    def load(name: str) -> ModuleType:
        spec = importlib.util.spec_from_file_location(name, LIVE_CONFTEST)
        assert spec is not None
        assert spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        names.append(name)
        spec.loader.exec_module(module)
        return module

    yield load
    for name in names:
        sys.modules.pop(name, None)


def test_importing_the_live_conftest_reads_no_env_file(loads: list[Path], fresh: Callable[[str], ModuleType]) -> None:
    fresh("live_conftest_import_probe")
    assert loads == []


def test_the_credential_check_is_what_reads_it(
    loads: list[Path], fresh: Callable[[str], ModuleType], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    module = fresh("live_conftest_lazy_probe")
    for name in module.CREDENTIALS:
        monkeypatch.delenv(name, raising=False)
    assert module.credential_present() is False
    assert loads == [REPO / ".env"]


def test_a_credential_already_exported_is_enough_on_its_own(
    loads: list[Path], fresh: Callable[[str], ModuleType], monkeypatch: pytest.MonkeyPatch
) -> None:
    module = fresh("live_conftest_exported_probe")
    monkeypatch.setenv(module.CREDENTIALS[0], "exported-for-this-test")
    assert module.credential_present() is True
    assert loads == []


DELEGATE_NAMES = (
    "DELEGATE_AUTH_TOKEN",
    "DELEGATE_ORG_ID",
    "DELEGATE_TENANT_ID",
    "DELEGATE_ORG_SLUG",
    "DELEGATE_TENANT_SLUG",
)

LOGIN = {
    "UIPATH_ACCESS_TOKEN": "login-token",
    "UIPATH_ORGANIZATION_ID": "login-org",
    "UIPATH_TENANT_ID": "login-tenant",
    "UIPATH_ORGANIZATION_NAME": "login-org-slug",
    "UIPATH_TENANT_NAME": "login-tenant-slug",
    "UIPATH_URL": "https://alpha.example/login-org-slug/login-tenant-slug",
}

SHELL_VALUE = "exported-for-this-test"


@pytest.fixture
def login_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A HOME of its own (``USERPROFILE``, which `Path.home` reads on Windows, too), with no `DELEGATE` name set;
    each name is put back as it was after the test."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for name in DELEGATE_NAMES:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    return tmp_path


def write_login(home: Path, values: dict[str, str]) -> None:
    path = home / ".uipath" / ".auth"
    path.parent.mkdir()
    path.write_text("".join(f"{name}={value}\n" for name, value in values.items()))


def test_the_uip_login_file_gives_the_delegate_credential(
    loads: list[Path], fresh: Callable[[str], ModuleType], login_home: Path
) -> None:
    write_login(login_home, LOGIN)
    module = fresh("live_conftest_login_probe")
    assert module.credential_present((DELEGATE_NAMES,)) is True
    assert [os.environ[name] for name in DELEGATE_NAMES] == [
        "login-token",
        "login-org",
        "login-tenant",
        "login-org-slug",
        "login-tenant-slug",
    ]
    assert loads == [REPO / ".env"]


def test_a_delegate_name_already_set_keeps_the_login_out(
    loads: list[Path], fresh: Callable[[str], ModuleType], login_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shell wins over the login as a whole: one set name, and no value comes from the file."""
    write_login(login_home, LOGIN)
    monkeypatch.setenv("DELEGATE_AUTH_TOKEN", SHELL_VALUE)
    fresh("live_conftest_login_shell_probe").load_uip_login()
    assert os.environ["DELEGATE_AUTH_TOKEN"] == SHELL_VALUE
    assert "DELEGATE_ORG_ID" not in os.environ


def test_an_incomplete_login_exports_nothing(
    loads: list[Path], fresh: Callable[[str], ModuleType], login_home: Path
) -> None:
    """A token without its organization would pair it with whatever ``.env`` names."""
    write_login(login_home, {name: value for name, value in LOGIN.items() if name != "UIPATH_TENANT_ID"})
    fresh("live_conftest_login_partial_probe").load_uip_login()
    assert not any(name in os.environ for name in DELEGATE_NAMES)


def test_no_login_file_exports_nothing(loads: list[Path], fresh: Callable[[str], ModuleType], login_home: Path) -> None:
    fresh("live_conftest_login_absent_probe").load_uip_login()
    assert not any(name in os.environ for name in DELEGATE_NAMES)
