"""The autouse fixture that keeps resolution out of the developer's shell, and its derivation.

``Settings`` and each plugin's ``HarnessSettings`` are ``BaseSettings``, so a field no test names
is read from ``os.environ``. The package's fixture clears those names; this is what says the
list of names is complete. It was not: eleven names were hand-listed, ``GEMINI_API_KEY`` was not
among them, and the antigravity corpus tasks therefore passed `preflight` on the one machine
that exported it and were refused on every machine that did not — CI included.
"""

from __future__ import annotations

import pytest
from pydantic_settings.sources import EnvSettingsSource

from coder_eval.schema.settings import Settings
from coder_eval_antigravity.settings import AntigravitySettings
from coder_eval_codex.settings import CodexSettings
from tests.unit.resolve.conftest import AMBIENT_SETTINGS_VARS, clear_ambient_settings, every_settings_model


def _names_pydantic_reads() -> set[str]:
    """Every environment name pydantic-settings itself would read a field of ``Settings`` or a plugin model from.

    Asked of the library rather than derived a second time, so this compares two answers instead
    of restating one: an ``env_prefix``, a bare-string ``validation_alias`` or an ``AliasPath``
    added to a model would make the two disagree.
    """
    names: set[str] = set()
    for model in every_settings_model():
        source = EnvSettingsSource(model)
        names |= {
            env_name.upper()
            for name, field in model.model_fields.items()
            for _, env_name, _ in source._extract_field_info(field, name)
        }
    return names


def test_every_plugin_settings_model_is_covered() -> None:
    assert {CodexSettings, AntigravitySettings} <= set(every_settings_model())


def test_the_cleared_names_cover_every_name_settings_reads() -> None:
    """A field added to `Settings` is cleared the moment it is added, or this fails."""
    assert _names_pydantic_reads() <= set(AMBIENT_SETTINGS_VARS)


def test_no_cleared_name_is_stale() -> None:
    """Nothing but ``PLUGIN_PATH`` is cleared without `Settings` reading it."""
    assert set(AMBIENT_SETTINGS_VARS) - _names_pydantic_reads() == {"PLUGIN_PATH"}


def test_clearing_makes_every_field_fall_back_to_its_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The behavioural half: each name is exported first, so a missed one shows as a read value.

    ``TELEMETRY_ENABLED`` is the probe, because its default is ``True`` and a string the shell
    can carry turns it off. A name the clearing missed leaves the setting reading ``"0"``.
    """
    for name in _names_pydantic_reads():
        monkeypatch.setenv(name, "0")
    clear_ambient_settings(monkeypatch)
    settings = Settings()
    assert settings.telemetry_enabled is True
    assert settings.anthropic_api_key is None
    assert AntigravitySettings().gemini_api_key is None
    assert CodexSettings().codex_base_url is None
