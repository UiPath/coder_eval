"""`Session`: one build of the settings, the two environ views, the redactor and the home."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coder_eval.pipeline.redact import REDACTED
from coder_eval.pipeline.session import Session
from coder_eval.schema.settings import Settings
from coder_eval_antigravity.settings import AntigravitySettings
from coder_eval_claude.settings import ClaudeSettings
from coder_eval_codex.settings import CodexSettings
from tests.unit.pipeline.conftest import KEY_A, plan_for


SECRET = "sk-ant-" + "s" * 40
ENVIRON = {"ANTHROPIC_API_KEY": SECRET, "PATH": "/usr/bin", "HOME": "/home/u"}


def _session(tmp_path: Path, environ: dict[str, str] | None = None) -> Session:
    return Session.from_environ(environ or ENVIRON, settings=Settings(), host_home=tmp_path / "home")


def test_the_plan_environ_holds_no_credential_and_the_host_environ_keeps_it(tmp_path: Path) -> None:
    session = _session(tmp_path)
    assert "ANTHROPIC_API_KEY" not in session.plan_environ
    assert session.plan_environ["PATH"] == "/usr/bin"
    assert session.host_environ["ANTHROPIC_API_KEY"] == SECRET


def test_the_repr_shows_no_environ_value(tmp_path: Path) -> None:
    text = repr(_session(tmp_path))
    assert SECRET not in text
    assert "host_environ" not in text
    assert "redactor" not in text


def test_a_store_of_the_session_redacts_a_credential_value(tmp_path: Path) -> None:
    store = _session(tmp_path).store(tmp_path / "run")
    store.write_plan(plan_for(KEY_A))
    path = store.write_task_json(KEY_A, {"note": f"the key is {SECRET}"})
    text = path.read_text(encoding="utf-8")
    assert SECRET not in text
    assert REDACTED in text


def test_the_session_copies_the_environ(tmp_path: Path) -> None:
    source = dict(ENVIRON)
    session = _session(tmp_path, source)
    source["LATER"] = "1"
    assert "LATER" not in session.host_environ
    assert "LATER" not in session.plan_environ


def test_the_defaults_are_the_users_home_and_loaded_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    session = Session.from_environ({})
    assert session.host_home == tmp_path
    assert isinstance(session.settings, Settings)


def test_a_credential_only_dotenv_holds_reaches_the_host_environ_and_the_redactor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`load_settings` loads ``.env`` into the process environment, so the copy is taken after it."""
    secret = "dotenv-" + "d" * 24
    (tmp_path / ".env").write_text(f"CUSTOM_TOKEN={secret}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CUSTOM_TOKEN", raising=False)
    session = Session.from_environ(os.environ, host_home=tmp_path)
    monkeypatch.delenv("CUSTOM_TOKEN")
    assert session.host_environ["CUSTOM_TOKEN"] == secret
    assert "CUSTOM_TOKEN" not in session.plan_environ
    assert session.redactor.redact(f"k {secret}") == f"k {REDACTED}"


def test_the_evaluate_session_holds_no_host_credential_and_keeps_the_redactor(tmp_path: Path) -> None:
    session = _session(tmp_path)
    graded = session.for_evaluate()
    assert graded.host_environ == session.plan_environ
    assert "ANTHROPIC_API_KEY" not in graded.host_environ
    assert graded.redactor is session.redactor
    assert graded.redactor.redact(SECRET) == REDACTED


def test_a_loaded_session_builds_each_kinds_own_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """With no ``settings`` the session reads the environment, so it builds every plugin's settings too."""
    monkeypatch.setattr("coder_eval.pipeline.session.load_settings", Settings)
    monkeypatch.setenv("CODEX_BASE_URL", "https://codex.example")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-from-the-shell")
    monkeypatch.setenv("IS_SANDBOX", "1")
    session = Session.from_environ({}, host_home=tmp_path)
    codex, antigravity = session.harness_settings["codex"], session.harness_settings["antigravity"]
    assert isinstance(codex, CodexSettings)
    assert codex.codex_base_url == "https://codex.example"
    assert isinstance(antigravity, AntigravitySettings)
    assert antigravity.gemini_api_key == "gm-from-the-shell"
    claude = session.harness_settings["claude-code"]
    assert isinstance(claude, ClaudeSettings)
    assert claude.is_sandbox == "1"
    assert "opencode" not in session.harness_settings


def test_a_pure_session_reads_no_plugin_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CODEX_BASE_URL", "https://codex.example")
    session = Session.from_environ({}, settings=Settings(), host_home=tmp_path)
    assert dict(session.harness_settings) == {}


def test_harness_settings_passed_in_are_kept(tmp_path: Path) -> None:
    mine = CodexSettings(codex_base_url=None, codex_model="m", codex_api_key=None, codex_api_version=None)
    session = Session.from_environ({}, settings=Settings(), host_home=tmp_path, harness_settings={"codex": mine})
    assert session.harness_settings["codex"] is mine


def test_plugin_settings_read_the_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The plugin settings are built after `load_settings` loaded ``.env``: a key only the file holds reaches them."""
    (tmp_path / ".env").write_text("GEMINI_API_KEY=gm-only-in-the-dotenv\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "recorded")
    monkeypatch.delenv("GEMINI_API_KEY")
    session = Session.from_environ({}, host_home=tmp_path)
    antigravity = session.harness_settings["antigravity"]
    assert isinstance(antigravity, AntigravitySettings)
    assert antigravity.gemini_api_key == "gm-only-in-the-dotenv"
