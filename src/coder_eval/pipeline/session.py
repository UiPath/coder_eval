"""One command's services, built once: the settings, the two environ views, the redactor and the home.

The settings are core `Settings` and each registered kind's own (`harness_settings`).

The CLI root callback builds the `Session` from the process environment; `testing.bench` and the
tests build it from a fake one. ``host_environ`` is the shell's environment: the redactor, a run's
agent environments and its own grade read it. ``plan_environ`` is its credential-free view, the
only environment `resolve` and `evaluate` see. Neither mapping, nor the redactor, is in the
``repr``, so a log line or a traceback with ``--showlocals`` prints no credential.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from coder_eval.harness.registry import settings_models
from coder_eval.pipeline.redact import Redactor
from coder_eval.pipeline.run_store import RunStore
from coder_eval.schema.inputs.credentials import credential_free_environ
from coder_eval.schema.settings import HarnessSettings, Settings, load_harness_settings, load_settings


@dataclass(frozen=True)
class Session:
    """The services every command shares. Build it with :meth:`from_environ`."""

    settings: Settings
    host_environ: Mapping[str, str] = field(repr=False)
    plan_environ: Mapping[str, str] = field(repr=False)
    redactor: Redactor = field(repr=False)
    host_home: Path
    harness_settings: Mapping[str, HarnessSettings] = field(repr=False, default=MappingProxyType({}))
    """Kind → that kind's own settings (`Harness.settings_model`); a kind that declares none has no entry."""

    @classmethod
    def from_environ(
        cls,
        environ: Mapping[str, str],
        *,
        settings: Settings | None = None,
        host_home: Path | None = None,
        harness_settings: Mapping[str, HarnessSettings] | None = None,
    ) -> Session:
        """A session over a read-only copy of ``environ``.

        With ``settings=None`` it calls `load_settings`, which loads ``.env`` into the process
        environment first, so a process ``environ`` is copied after the file's values are in it;
        then, unless ``harness_settings`` is given, it builds each registered kind's own settings
        from that environment. A caller that needs a pure session (a test, the bench) passes
        ``settings``, and its ``harness_settings`` or none. ``host_home`` defaults to the user's home.
        """
        loaded = settings if settings is not None else load_settings()
        if harness_settings is None:
            harness_settings = registered_harness_settings() if settings is None else {}
        host = MappingProxyType(dict(environ))
        return cls(
            settings=loaded,
            harness_settings=MappingProxyType(dict(harness_settings)),
            host_environ=host,
            plan_environ=MappingProxyType(credential_free_environ(host)),
            redactor=Redactor.from_environ(host),
            host_home=host_home if host_home is not None else Path.home(),
        )

    def for_evaluate(self) -> Session:
        """This session with ``host_environ`` replaced by the credential-free ``plan_environ``.

        The grade of a run someone else produced never sees the shell's credentials; the redactor
        is kept, so the shell's values are still redacted.
        """
        return dataclasses.replace(self, host_environ=self.plan_environ)

    def store(self, path: Path) -> RunStore:
        """The run at ``path``, every write redacted with this session's credential values."""
        return RunStore(path, redactor=self.redactor)


def registered_harness_settings() -> dict[str, HarnessSettings]:
    """Every registered kind's own settings, read from the process environment as it is now."""
    return load_harness_settings(settings_models())
