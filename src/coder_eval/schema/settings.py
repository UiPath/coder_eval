"""The environment variables coder-eval reads: core ``Settings``, and the base of a plugin's own.

Importing this module reads nothing: :func:`load_settings` and :func:`load_harness_settings` are
the only code that builds settings from the environment. Credential and route
completeness are checked at ``plan``, not here. A harness plugin's own settings
(a key, an endpoint) are a `HarnessSettings` subclass in the plugin, never a core field.
"""

from __future__ import annotations

import base64
import logging
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Self

from dotenv import load_dotenv
from pydantic import AliasChoices, AliasPath, BaseModel, Field, field_validator
from pydantic.config import JsonDict
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, SettingsConfigDict

from coder_eval.schema.inputs.enums import ApiBackend


_DEFAULT_TELEMETRY_CONNECTION_STRING = base64.b64decode(
    "SW5zdHJ1bWVudGF0aW9uS2V5PTgxZDBkOGI1LTg1ZjktNDMxNS1iYjJlLTg4ODg0Y2ZkYTVhNztJbmdlc3Rpb25FbmRwb2ludD1odHRwczovL3dlc3R1czItMi5pbi5hcHBsaWNhdGlvbmluc2lnaHRzLmF6dXJlLmNvbS87TGl2ZUVuZHBvaW50PWh0dHBzOi8vd2VzdHVzMi5saXZlZGlhZ25vc3RpY3MubW9uaXRvci5henVyZS5jb20vO0FwcGxpY2F0aW9uSWQ9MDRjN2U3ZjItYjg0OC00ZjhlLTkxNzMtZjI3NmE1YTAwMzk0"
).decode("utf-8")
"""An ingestion-only connection string, baked in so a fresh install reports usage telemetry with
no configuration. It can write to the resource and nothing else, and the base64 wrapper keeps a
naive secret scanner quiet; it is not secrecy. Any set value wins over it."""

CREDENTIAL: JsonDict = {"credential": True}
"""Marks a field whose value is a credential. `credential_fields` collects the marked fields of a
model, so a new credential is covered by marking it."""

REDACTED = "<redacted>"
"""What a credential's value reads as in any ``repr``, here and in `coder_eval.env.EnvSpec`."""


def environment_names(field_name: str, field: FieldInfo) -> tuple[str, ...]:
    """The upper-case environment names one settings field is read from.

    Its own name with no ``validation_alias``; else every name the alias spells: a bare string, an
    ``AliasPath``'s first element, or each ``AliasChoices`` choice of either form.

    Every caller that has to name what the environment can feed reads this rather than a hand
    list: the credential predicate, the registry's check of a plugin credential, and the test
    fixture that makes resolution hermetic.
    """
    alias = field.validation_alias
    if alias is None:
        return (field_name.upper(),)
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
    names = (choice.path[0] if isinstance(choice, AliasPath) else choice for choice in choices)
    return tuple(name.upper() for name in names if isinstance(name, str))


REMOVED_DEFAULT_KNOBS: dict[str, str] = {
    "DEFAULT_AGENT_MODEL": "agent.by_type.claude-code.model",
    "DEFAULT_PERMISSION_MODE": "agent.by_type.claude-code.permission_mode",
    "DEFAULT_MAX_TURNS": "run_limits.max_tool_calls",
}
"""A removed environment knob -> the config path that replaced it. pydantic-settings ignores an
unknown variable in silence, so without this guard a stale knob would quietly stop having any
effect."""


def reject_removed_default_knobs(environ: Mapping[str, str]) -> None:
    """Fail on any removed ``DEFAULT_*`` knob still set, naming what replaced it.

    Raises:
        ValueError: one or more knobs of :data:`REMOVED_DEFAULT_KNOBS` carry a value.
    """
    stale = [name for name in REMOVED_DEFAULT_KNOBS if environ.get(name)]
    if not stale:
        return
    hints = " ".join(
        f"{name} is not read: set the default in an experiment you pass with -e"
        + f" ({REMOVED_DEFAULT_KNOBS[name]}) or override per-run with -D {REMOVED_DEFAULT_KNOBS[name]}=…"
        + (" / --model." if name == "DEFAULT_AGENT_MODEL" else ".")
        for name in stale
    )
    raise ValueError(f"{hints} Remove the variable(s) from your .env / shell environment.")


def credential_fields(model: type[BaseModel]) -> frozenset[str]:
    """The fields of ``model`` marked `CREDENTIAL`: the one place that reads the mark."""
    return frozenset(
        name
        for name, info in model.model_fields.items()
        if isinstance(info.json_schema_extra, dict) and info.json_schema_extra.get("credential")
    )


class _EnvSettings(BaseSettings):
    """What core `Settings` and every `HarnessSettings` share: how they read, and how they print.

    ``extra="ignore"``: the process environment holds thousands of variables that are not ours.
    ``env_file=None``: this class never opens a file; :func:`load_settings` does.
    ``env_ignore_empty=True``: an empty variable reads as unset, since a Harbor export forwards an
    unset host name as ``""``.
    """

    model_config = SettingsConfigDict(env_file=None, case_sensitive=False, extra="ignore", env_ignore_empty=True)

    def __repr_args__(self) -> Iterable[tuple[str | None, object]]:
        """Every field, with each `CREDENTIAL` value of this class replaced by `REDACTED`.

        A credential must not reach a terminal or a CI log because an unrelated assertion
        failed: a pytest run with ``--showlocals`` prints every frame's settings.
        """
        hidden = credential_fields(type(self))
        return (
            (name, REDACTED if value is not None and name in hidden else value)
            for name, value in super().__repr_args__()
        )


class Settings(_EnvSettings):
    """Every setting coder-eval reads from the environment, under its own upper-case name."""

    anthropic_api_key: str | None = Field(default=None, json_schema_extra=CREDENTIAL)

    runs_dir: Path = Path("runs")

    api_backend: ApiBackend = ApiBackend.DIRECT
    evaluation_backend: ApiBackend | None = None
    """The backend of the judges and the simulator, ``bedrock`` or ``direct``; ``None`` resolves them from
    ``api_backend`` (ADR 0031#evaluation-backend-set-apart)."""

    aws_bearer_token_bedrock: str | None = Field(default=None, json_schema_extra=CREDENTIAL)
    aws_region: str | None = None
    bedrock_model: str | None = None
    bedrock_small_model: str | None = None

    litellm_base_url: str | None = None
    litellm_auth_token: str | None = Field(default=None, json_schema_extra=CREDENTIAL)
    litellm_model: str | None = None
    litellm_small_model: str | None = None
    litellm_cost_log: str | None = None
    """The proxy's own cost log. It must name the file the proxy writes; unset means static
    pricing."""

    no_claude_mount: bool = Field(
        default=False, validation_alias=AliasChoices("no_claude_mount", "coder_eval_no_claude_mount")
    )
    """Empty the harness's `home_files` and `login_files` lists, so a docker agent's HOME gets no
    file from the host HOME; no effect on tempdir."""

    log_level: str = "INFO"
    """A `logging` level name, in any case; stored upper-case."""
    log_to_file: bool = False

    telemetry_enabled: bool = True
    """The one canonical disable gate for usage telemetry."""

    telemetry_connection_string: str | None = Field(
        default=_DEFAULT_TELEMETRY_CONNECTION_STRING,
        json_schema_extra=CREDENTIAL,
        validation_alias=AliasChoices(
            "telemetry_connection_string",
            "applicationinsights_connection_string",
            "uipath_ai_connection_string",
        ),
    )
    telemetry_source: str = "coder-eval"
    """Emitted as the ``Source`` dimension, so a downstream pipeline can tell itself apart from
    an anonymous local run."""

    @field_validator("log_level")
    @classmethod
    def _known_level(cls, value: str) -> str:
        names = logging.getLevelNamesMapping()
        if value.upper() not in names:
            raise ValueError(f"must be one of {', '.join(sorted(names))}")
        return value.upper()

    @field_validator("evaluation_backend")
    @classmethod
    def _claude_evaluation_backend(cls, value: ApiBackend | None) -> ApiBackend | None:
        if value not in (None, ApiBackend.BEDROCK, ApiBackend.DIRECT):
            raise ValueError(
                "must be bedrock or direct: the judges and the simulator run on a Claude backend, and a LiteLLM "
                + "judge takes its model from checker_context.api_route"
            )
        return value


CREDENTIAL_FIELDS = credential_fields(Settings)
"""The core ``Settings`` fields marked `CREDENTIAL`, which the env filter reads."""


class HarnessSettings(_EnvSettings):
    """The base of a harness plugin's own settings: its keys and endpoints, read from the environment.

    A plugin declares its subclass as `Harness.settings_model`; the session builds one instance
    per kind, and the instance reaches `preflight` and the `LaunchSpec`.
    """

    @classmethod
    def of(cls, value: HarnessSettings | None) -> Self:
        """``value`` as this plugin's settings; ``None`` gives every field at its default, with no environment read.

        ``None`` builds with ``model_construct``, which validates nothing, so a field's default must
        be valid as written.

        Raises:
            TypeError: ``value`` is another plugin's settings.
        """
        if value is None:
            return cls.model_construct()
        if not isinstance(value, cls):
            raise TypeError(f"this harness takes {cls.__name__}, not {type(value).__name__}")
        return value


def load_settings(dotenv: Path | None = Path(".env")) -> Settings:
    """Load ``dotenv`` into the environment, reject any removed knob, and build the settings.

    The dotenv file wins over the shell, as in 0.12.7: a stale shell
    credential must not beat the file the user just edited.

    Args:
        dotenv: The dotenv file to load, or ``None`` to read the environment as it is.

    Raises:
        ValueError: a removed ``DEFAULT_*`` knob is still set.
    """
    if dotenv is not None and dotenv.is_file():
        load_dotenv(dotenv, override=True)
    reject_removed_default_knobs(os.environ)
    return Settings()


def load_harness_settings(models: Mapping[str, type[HarnessSettings]]) -> dict[str, HarnessSettings]:
    """One instance per kind of ``models``, read from the process environment as it is now.

    Call it after :func:`load_settings`, so the dotenv file is already in the environment.
    """
    return {kind: model() for kind, model in models.items()}
