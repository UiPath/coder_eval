"""``Settings`` reads its upper-case variables, and only ``load_settings`` touches the world."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import Field, ValidationError

from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.settings import (
    CREDENTIAL,
    CREDENTIAL_FIELDS,
    REDACTED,
    REMOVED_DEFAULT_KNOBS,
    HarnessSettings,
    Settings,
    credential_fields,
    load_harness_settings,
    load_settings,
    reject_removed_default_knobs,
)


REPO = Path(__file__).resolve().parents[3]

ENVIRONMENT_NAMES = [
    "ANTHROPIC_API_KEY",
    "RUNS_DIR",
    "API_BACKEND",
    "EVALUATION_BACKEND",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_REGION",
    "BEDROCK_MODEL",
    "BEDROCK_SMALL_MODEL",
    "LITELLM_BASE_URL",
    "LITELLM_AUTH_TOKEN",
    "LITELLM_MODEL",
    "LITELLM_SMALL_MODEL",
    "LITELLM_COST_LOG",
    "LOG_LEVEL",
    "TELEMETRY_SOURCE",
]


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [*ENVIRONMENT_NAMES, *REMOVED_DEFAULT_KNOBS, "LOG_TO_FILE", "TELEMETRY_ENABLED"]:
        monkeypatch.delenv(name, raising=False)
    for alias in (
        "TELEMETRY_CONNECTION_STRING",
        "APPLICATIONINSIGHTS_CONNECTION_STRING",
        "UIPATH_AI_CONNECTION_STRING",
    ):
        monkeypatch.delenv(alias, raising=False)


@pytest.mark.parametrize("name", ENVIRONMENT_NAMES)
def test_each_field_reads_its_upper_case_variable(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    value = {"API_BACKEND": "direct", "EVALUATION_BACKEND": "bedrock", "LOG_LEVEL": "DEBUG"}.get(name, "sentinel")
    monkeypatch.setenv(name, value)
    assert str(getattr(Settings(), name.lower())) == value


def test_the_defaults() -> None:
    settings = Settings()
    assert settings.runs_dir == Path("runs")
    assert settings.api_backend is ApiBackend.DIRECT
    assert settings.evaluation_backend is None
    assert settings.log_level == "INFO"
    assert settings.log_to_file is False
    assert settings.telemetry_enabled is True
    assert settings.telemetry_source == "coder-eval"
    assert settings.anthropic_api_key is None


@pytest.mark.parametrize("backend", sorted(set(ApiBackend) - {ApiBackend.BEDROCK, ApiBackend.DIRECT}))
def test_an_evaluation_backend_other_than_bedrock_or_direct_is_refused(
    backend: ApiBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EVALUATION_BACKEND", backend.value)
    with pytest.raises(ValidationError) as refused:
        Settings()
    assert "evaluation_backend" in str(refused.value)
    assert "must be bedrock or direct" in str(refused.value)


def test_the_baked_in_telemetry_string_is_an_ingestion_key() -> None:
    connection = Settings().telemetry_connection_string
    assert connection is not None
    assert connection.startswith("InstrumentationKey=")


@pytest.mark.parametrize(
    "alias",
    ["TELEMETRY_CONNECTION_STRING", "APPLICATIONINSIGHTS_CONNECTION_STRING", "UIPATH_AI_CONNECTION_STRING"],
)
def test_every_telemetry_alias_overrides_the_default(alias: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(alias, "InstrumentationKey=mine")
    assert Settings().telemetry_connection_string == "InstrumentationKey=mine"


def test_an_unrelated_variable_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOMETHING_ELSE_ENTIRELY", "1")
    assert Settings().log_level == "INFO"


@pytest.mark.parametrize("knob", sorted(REMOVED_DEFAULT_KNOBS))
def test_a_removed_knob_is_rejected_by_name(knob: str) -> None:
    with pytest.raises(ValueError, match=knob) as caught:
        reject_removed_default_knobs({knob: "x"})
    assert REMOVED_DEFAULT_KNOBS[knob] in str(caught.value)


def test_a_removed_knob_points_at_an_experiment_and_an_override() -> None:
    """A wheel's CLI reads its packaged copy, not ``experiments/default.yaml``, so the message never names it."""
    with pytest.raises(ValueError, match="DEFAULT_AGENT_MODEL is not read") as caught:
        reject_removed_default_knobs({"DEFAULT_AGENT_MODEL": "x"})
    message = str(caught.value)
    assert "-e" in message
    assert "-D" in message
    assert "experiments/default.yaml" not in message


def test_an_empty_removed_knob_is_not_a_value() -> None:
    reject_removed_default_knobs(dict.fromkeys(REMOVED_DEFAULT_KNOBS, ""))


def test_load_settings_rejects_a_removed_knob(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEFAULT_AGENT_MODEL", "claude-haiku-4-5-20251001")
    with pytest.raises(ValueError, match="DEFAULT_AGENT_MODEL"):
        load_settings(dotenv=None)


def test_load_settings_without_a_dotenv_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    assert load_settings(dotenv=None).log_level == "DEBUG"


def test_a_dotenv_value_wins_over_the_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    dotenv = tmp_path / ".env"
    dotenv.write_text("LOG_LEVEL=DEBUG\n", encoding="utf-8")
    assert load_settings(dotenv=dotenv).log_level == "DEBUG"


def test_a_missing_dotenv_path_is_not_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    assert load_settings(dotenv=tmp_path / "absent.env").log_level == "WARNING"


def test_the_telemetry_default_is_not_written_as_a_literal() -> None:
    """The baked-in string stays base64-wrapped, so a naive secret scanner stays quiet."""
    source = (REPO / "src" / "coder_eval" / "schema" / "settings.py").read_text(encoding="utf-8")
    assert "InstrumentationKey=" not in source


def test_every_credential_field_is_redacted_in_the_repr() -> None:
    """A pytest run with ``--showlocals`` prints any frame holding a `Settings`.

    Read off the `CREDENTIAL` marker rather than a hand list, so a field is covered the moment
    it is marked, and apart from `CREDENTIAL_FIELDS`, so the set the repr reads is checked too.
    """
    marked = [
        name
        for name, info in Settings.model_fields.items()
        if isinstance(info.json_schema_extra, dict) and info.json_schema_extra == CREDENTIAL
    ]
    assert set(marked) == CREDENTIAL_FIELDS
    assert marked, "no field is marked a credential, so this case proves nothing"
    values = {name: f"secret-value-for-{name}" for name in marked}
    printed = repr(Settings(**values))
    for name, value in values.items():
        assert value not in printed, name
        assert f"{name}={REDACTED!r}" in printed, name


def test_a_setting_that_is_not_a_credential_is_still_printed() -> None:
    assert "litellm_model='gpt-5.6-luna'" in repr(Settings(litellm_model="gpt-5.6-luna"))


def test_a_credential_that_is_unset_reads_as_unset_rather_than_redacted() -> None:
    """`None` is not a value to hide, and a repr that hid it would read as a set credential."""
    assert "anthropic_api_key=None" in repr(Settings(anthropic_api_key=None))


def test_an_empty_variable_reads_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Harbor export forwards an unset host name as ``""``; it must not fail the enum or the bool."""
    monkeypatch.setenv("API_BACKEND", "")
    monkeypatch.setenv("TELEMETRY_ENABLED", "")
    settings = Settings()
    assert settings.api_backend is ApiBackend.DIRECT
    assert settings.telemetry_enabled is True


def test_an_empty_connection_string_means_the_default_not_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one change in meaning ``env_ignore_empty`` makes: disable telemetry with TELEMETRY_ENABLED=false."""
    for name in ("TELEMETRY_CONNECTION_STRING", "APPLICATIONINSIGHTS_CONNECTION_STRING", "UIPATH_AI_CONNECTION_STRING"):
        monkeypatch.delenv(name, raising=False)
    default = Settings().telemetry_connection_string
    monkeypatch.setenv("TELEMETRY_CONNECTION_STRING", "")
    monkeypatch.setenv("RUNS_DIR", "")
    settings = Settings()
    assert settings.telemetry_connection_string == default
    assert settings.runs_dir == Path("runs")


@pytest.mark.parametrize(("value", "expected"), [("1", True), ("true", True), ("0", False), ("false", False)])
def test_the_claude_home_opt_out_reads_its_baseline_variable(
    value: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pydantic's bool parsing: ``0`` and ``false`` are off, where 0.12.7 takes any value as on."""
    monkeypatch.delenv("NO_CLAUDE_MOUNT", raising=False)
    monkeypatch.setenv("CODER_EVAL_NO_CLAUDE_MOUNT", value)
    assert Settings().no_claude_mount is expected


def test_the_claude_home_opt_out_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODER_EVAL_NO_CLAUDE_MOUNT", raising=False)
    monkeypatch.delenv("NO_CLAUDE_MOUNT", raising=False)
    assert Settings().no_claude_mount is False


class _PluginSettings(HarnessSettings):
    """A plugin's own settings, as a harness package declares them."""

    plugin_endpoint: str | None = None
    plugin_api_key: str | None = Field(default=None, json_schema_extra=CREDENTIAL)


class _OtherSettings(HarnessSettings):
    other_model: str | None = None


class TestHarnessSettings:
    def test_of_returns_its_own_instance(self) -> None:
        mine = _PluginSettings(plugin_endpoint="https://x", plugin_api_key=None)
        assert _PluginSettings.of(mine) is mine

    def test_of_none_is_every_default_with_no_environment_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PLUGIN_ENDPOINT", "https://from-the-shell")
        assert _PluginSettings.of(None).plugin_endpoint is None

    def test_of_refuses_another_plugins_settings(self) -> None:
        with pytest.raises(TypeError, match="this harness takes _PluginSettings, not _OtherSettings"):
            _PluginSettings.of(_OtherSettings(other_model=None))

    def test_a_plugin_credential_is_redacted_in_the_repr(self) -> None:
        shown = repr(_PluginSettings(plugin_endpoint="https://x", plugin_api_key="sk-secret"))
        assert "sk-secret" not in shown
        assert REDACTED in shown
        assert "https://x" in shown

    def test_an_empty_variable_reads_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PLUGIN_ENDPOINT", "")
        assert _PluginSettings().plugin_endpoint is None

    def test_load_builds_each_model_from_the_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PLUGIN_ENDPOINT", "https://env")
        monkeypatch.setenv("OTHER_MODEL", "m-1")
        loaded = load_harness_settings({"plugin": _PluginSettings, "other": _OtherSettings})
        assert isinstance(loaded["plugin"], _PluginSettings)
        assert loaded["plugin"].plugin_endpoint == "https://env"
        assert isinstance(loaded["other"], _OtherSettings)
        assert loaded["other"].other_model == "m-1"


def test_credential_fields_of_settings_is_the_credential_set() -> None:
    assert credential_fields(Settings) == CREDENTIAL_FIELDS
    assert credential_fields(_PluginSettings) == {"plugin_api_key"}


@pytest.mark.parametrize(
    "field",
    ["codex_model", "codex_api_key", "codex_base_url", "codex_api_version", "gemini_api_key", "antigravity_model"],
)
def test_core_settings_name_no_vendor(field: str) -> None:
    """A plugin owns its keys and endpoints; core names none of them."""
    assert field not in Settings.model_fields


def test_a_lower_case_log_level_is_stored_upper_case() -> None:
    assert Settings(log_level="info").log_level == "INFO"


def test_an_unknown_log_level_is_refused_with_the_valid_names() -> None:
    with pytest.raises(ValueError, match=r"must be one of .*DEBUG.*WARNING"):
        Settings(log_level="bogus")
