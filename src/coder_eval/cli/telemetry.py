"""Usage telemetry via OpenTelemetry → Azure Application Insights ``customEvents``.

An opt-out side channel that is never part of the eval data path: ``CoderEval.Run.Start`` when
`run` or `execute` starts, ``CoderEval.Task.End`` as each replicate it executes or grades ends,
and one ``CoderEval.Cli.<name>`` event per command, carrying enums, counts, durations, an
anonymous per-install id and non-PII platform identity — never a prompt, a file's content or a
path; a task or variant id only as `hash_identifier`. On by default through the connection string
`Settings` bakes in; ``TELEMETRY_ENABLED=false`` is the one switch. The first run that
initializes it prints a one-time notice to stderr.

Every function that sets up, sends or flushes telemetry catches ``Exception`` and logs rather than
raises; the event builders are pure. Telemetry never breaks a command.
"""

from __future__ import annotations

import atexit
import functools
import hashlib
import json
import logging
import os
import platform
import sys
import uuid
import warnings
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import typer

from coder_eval.harness.registry import registry
from coder_eval.kernel.timing import WallClock, elapsed_ms
from coder_eval.pipeline.options import RunOptions
from coder_eval.pipeline.resume import Decision
from coder_eval.pipeline.run import FinishedHook, RunResult, parallelism
from coder_eval.schema.records.common import ReplicateKey, ms, score_value
from coder_eval.schema.records.index import RowSummary
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.settings import Settings
from coder_eval.schema.status import FinalStatus, report_bucket


logger = logging.getLogger(__name__)

type Scalar = str | int | float | bool

EVENTS_LOGGER_NAME = "coder_eval.telemetry.events"
RUN_START_EVENT = "CoderEval.Run.Start"
"""What `run` and `execute` send once their task files expand."""
TASK_END_EVENT = "CoderEval.Task.End"
"""What each replicate that a command executes or grades sends when it ends."""

CUSTOM_EVENT_NAME_ATTR = "microsoft.custom_event.name"
"""What the Azure Monitor exporter reads to route a record to ``customEvents``."""

TELEMETRY_SCHEMA_VERSION = "1"
"""Stamped on every event, so the dashboard's queries can tell a breaking rename."""

FLUSH_TIMEOUT_MILLIS = 5000

EXPORTER_LOGGER_NAME = "azure"
"""The exporter's SDK logs every HTTP request at INFO; the CLI shows only its warnings."""

CODE_ATTRIBUTE_PREFIX = "code."
"""The source-location attributes the OTel bridge adds; one of them is an install path."""

FIRST_RUN_NOTICE = (
    "coder-eval collects anonymous usage telemetry (command names, outcomes, counts, durations, "
    "an anonymous per-install id, and platform info — never prompts, file contents, or repo paths) "
    "to help improve the tool.\n"
    "It is on by default. Disable it any time with TELEMETRY_ENABLED=false."
)

UNKNOWN_AGENT_TYPE = "other"
"""What ``Run.Start`` sends for a ``--type`` that names no registered harness: the text is unchecked."""

_STATUS_NAMES: Mapping[FinalStatus, str] = {FinalStatus.MODEL_TURNS_EXHAUSTED: "MAX_TURNS_EXHAUSTED"}
"""The one status whose 0.12.7 name differs; the dashboards filter on the name."""

command_counts: ContextVar[Mapping[str, Scalar] | None] = ContextVar("command_counts", default=None)
"""What the running command learned about its run — ``Rows``, ``Succeeded`` and so on — merged
into its event. `run`, `execute` and `evaluate` set it; the others leave it unset."""

_RESERVED_LOGRECORD_ATTRS: frozenset[str] = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}


class _State:
    """The process's telemetry, built once by `init_telemetry` and torn down by `shutdown_telemetry`."""

    events_logger: logging.Logger | None = None
    provider: Any = None
    handler: logging.Handler | None = None
    default_props: dict[str, str] = {}  # noqa: RUF012 — replaced whole, never mutated in place


def _exporter_factory(connection_string: str) -> Any:
    """The Azure Monitor exporter; a seam the tests patch so no exporter is built there."""
    from azure.monitor.opentelemetry.exporter import AzureMonitorLogExporter

    return AzureMonitorLogExporter(connection_string=connection_string)


def _event_handler(provider: Any) -> logging.Handler:
    """The OTel bridge handler, minus the ``code.*`` attributes it adds to every record.

    ``code.file.path`` is where coder-eval is installed, often under the user's home directory:
    a path, which no event may carry. The event-schema test pins the key set, so an
    OTel release that renames the hook fails there rather than leaking.
    """
    from opentelemetry.sdk._logs import LoggingHandler

    class _WithoutCodeLocation(LoggingHandler):
        @staticmethod
        def _get_attributes(record: logging.LogRecord) -> Any:
            attributes = LoggingHandler._get_attributes(record)  # noqa: SLF001 — the one hook the bridge offers
            return {
                key: value for key, value in (attributes or {}).items() if not key.startswith(CODE_ATTRIBUTE_PREFIX)
            }

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return _WithoutCodeLocation(level=logging.INFO, logger_provider=provider)


def init_telemetry(settings: Settings, *, version: str) -> None:
    """Initialize telemetry once per process; a no-op when disabled or already done."""
    try:
        if _State.events_logger is not None:
            return
        if not settings.telemetry_enabled or not settings.telemetry_connection_string:
            return
        from opentelemetry.sdk._logs import LoggerProvider
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
        from opentelemetry.sdk.resources import Resource

        try:
            exporter = _exporter_factory(settings.telemetry_connection_string)
        except Exception:  # noqa: BLE001 reason: its message can echo the connection string, a credential docs/design/architecture.md#telemetry
            logger.warning("telemetry connection string is invalid; telemetry disabled")
            return
        logging.getLogger(EXPORTER_LOGGER_NAME).setLevel(logging.WARNING)
        provider = LoggerProvider(resource=Resource.create({"service.name": "coder-eval"}))
        provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
        handler = _event_handler(provider)
        events_logger = logging.getLogger(EVENTS_LOGGER_NAME)
        events_logger.setLevel(logging.INFO)
        events_logger.propagate = False
        for stale in list(events_logger.handlers):
            events_logger.removeHandler(stale)
        events_logger.addHandler(handler)
        _State.default_props = _process_dimensions(settings, version)
        _State.provider, _State.handler, _State.events_logger = provider, handler, events_logger
        atexit.register(shutdown_telemetry)
        _maybe_show_first_run_notice()
    except Exception as exc:
        logger.warning("telemetry init failed: %s", type(exc).__name__, exc_info=True)


def track_event(name: str, properties: Mapping[str, Scalar] | None = None) -> None:
    """Emit one custom event; a no-op before `init_telemetry` ran."""
    try:
        if _State.events_logger is None:
            return
        merged = {**_State.default_props, **_coerce(properties)}
        _State.events_logger.info(name, extra={CUSTOM_EVENT_NAME_ATTR: name, **merged})
    except Exception as exc:
        logger.warning("telemetry track_event failed: %s", type(exc).__name__, exc_info=True)


def track_command[F: Callable[..., Any]](name: str) -> Callable[[F], F]:
    """Wrap a command so it emits ``CoderEval.Cli.<name>`` once, however it exits.

    ``Status``, ``DurationMs`` and ``ErrorType`` on every path — a return, a `typer.Exit`, an
    exception, Ctrl-C — and the counts the command left on `command_counts`. The original exit
    or exception always propagates.
    """

    def wrap(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            clock = WallClock()
            started = clock.now()
            token = command_counts.set(None)
            status, error_type = "Succeeded", ""
            try:
                return func(*args, **kwargs)
            except typer.Exit as exc:
                if exc.exit_code:
                    status, error_type = "Failed", "Exit"
                raise
            except (KeyboardInterrupt, SystemExit) as exc:
                status, error_type = "Failed", type(exc).__name__
                raise
            except Exception as exc:
                status, error_type = "Failed", type(exc).__name__
                raise
            finally:
                event: dict[str, Scalar] = {
                    "Status": status,
                    "DurationMs": int(elapsed_ms(started, clock.now())),
                    "ErrorType": error_type,
                }
                track_event(f"CoderEval.Cli.{name}", {**event, **(command_counts.get() or {})})
                command_counts.reset(token)

        return wrapper  # pyright: ignore[reportReturnType] — functools.wraps keeps the signature; the COMMANDS loop passes a union of signatures, so a ParamSpec cannot carry it

    return wrap


def flush_telemetry(timeout_millis: int = FLUSH_TIMEOUT_MILLIS) -> None:
    """Force-flush buffered events; a no-op before `init_telemetry` ran."""
    try:
        if _State.provider is not None:
            _State.provider.force_flush(timeout_millis)
    except Exception as exc:
        logger.warning("telemetry flush failed: %s", type(exc).__name__, exc_info=True)


def shutdown_telemetry() -> None:
    """Flush and tear down, leaving the module ready for a clean re-init."""
    try:
        provider = _State.provider
        if provider is None:
            return
        if _State.events_logger is not None and _State.handler is not None:
            _State.events_logger.removeHandler(_State.handler)
        _State.events_logger, _State.provider, _State.handler, _State.default_props = None, None, None, {}
        provider.force_flush()
        provider.shutdown()
    except Exception as exc:
        logger.warning("telemetry shutdown failed: %s", type(exc).__name__, exc_info=True)


def report_run(outcome: RunResult, plan: Plan, options: RunOptions) -> None:
    """Leave a run's counts for the command's event: the tallies of what it reports (for `evaluate`,
    the replicates it graded) and how it was run, no ids."""
    try:
        tally = outcome.reported.tallies.run
        docker = any(entry.driver == "docker" for entry in plan.tasks)
        command_counts.set(
            {
                "Rows": tally.rows,
                "Succeeded": tally.succeeded,
                "Failed": tally.failed,
                "Error": tally.error + tally.infra_error,
                "Ungraded": tally.ungraded,
                "MaxParallel": parallelism(plan, options.phases),
                "Resume": options.resume,
                "Grade": "grade" in options.phases,
                "Driver": "docker" if docker else "tempdir",
            }
        )
    except Exception as exc:
        logger.warning("telemetry report_run failed: %s", type(exc).__name__, exc_info=True)


def report_run_start(options: RunOptions, *, task_files: int, stream: str | None, experiment: bool) -> None:
    """Send ``CoderEval.Run.Start`` with the 0.12.7 dimensions: how the run was asked for, no ids.

    `run` and `execute` send it once the task files expand, before the plan compiles.
    """
    try:
        track_event(
            RUN_START_EVENT,
            {
                "TaskFileCount": task_files,
                "MaxParallel": options.plan.max_parallel,
                "AgentType": _agent_type(options.plan.agent_type),
                "StreamMode": stream or "none",
                "Resume": options.resume,
                "ExperimentProvided": experiment,
                "Grade": "grade" in options.phases,
            },
        )
    except Exception as exc:
        logger.warning("telemetry report_run_start failed: %s", type(exc).__name__, exc_info=True)


def _agent_type(kind: str | None) -> str:
    """The ``--type`` kind as ``Run.Start`` sends it: ``default`` when none, a registered kind as
    itself, anything else as `UNKNOWN_AGENT_TYPE`."""
    if kind is None:
        return "default"
    return kind if kind in registry() else UNKNOWN_AGENT_TYPE


def hash_identifier(value: str) -> str:
    """The first 16 hex characters of the SHA-256 of ``value``; ``""`` for ``""``, so a missing id
    stays apart from a present one."""
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def task_end_event(row: RowSummary, *, driver: str) -> dict[str, Scalar]:
    """The 0.12.7 ``CoderEval.Task.End`` dimensions of ``row``; an unmeasured value is left out, not 0."""
    props: dict[str, Scalar] = {
        "TaskId": hash_identifier(row.task_id),
        "VariantId": hash_identifier(row.key.variant_id),
        "Status": _STATUS_NAMES.get(row.status, row.status.value),
        "Category": report_bucket(row.status, boundary=None),
        "Iterations": row.iteration_count,
        "AgentType": row.harness_kind or "",
        "Model": row.model_used or "",
        "Driver": driver,
        "EarlyStopped": row.stopped_early,
        "EarlyStopReason": row.early_stop_reason or "",
    }
    if (execute_ms := ms(row.duration)) is not None:
        props["DurationMs"] = int(execute_ms + (row.grading_ms or 0.0))
    if (score := score_value(row.weighted_score)) is not None:
        props["Score"] = float(score)
    for name, value in (
        ("StartupMs", row.startup_ms),
        ("GenerationMs", row.generation_ms),
        ("ToolExecMs", row.tool_ms),
        ("TeardownMs", row.teardown_ms),
    ):
        if value is not None:
            props[name] = float(value)
    return props


def task_end_reporter(plan: Plan, *, decisions: Mapping[ReplicateKey, Decision | None] | None = None) -> FinishedHook:
    """An ``on_finished`` hook that sends ``CoderEval.Task.End`` for each entry that ends with a row,
    except an entry whose decision is ``skip``, and an entry whose decision is ``grade`` (a resumed
    row that had no grade) that still has none. It never raises."""
    drivers = {entry.key: entry.driver for entry in plan.tasks}

    def report(key: ReplicateKey, row: RowSummary | None) -> None:
        try:
            decision = decisions.get(key) if decisions is not None else None
            if row is None or decision == "skip" or (decision == "grade" and not row.has_grade):
                return
            track_event(TASK_END_EVENT, task_end_event(row, driver=drivers.get(key, "")))
        except Exception as exc:
            logger.warning("telemetry task end failed: %s", type(exc).__name__, exc_info=True)

    return report


def _process_dimensions(settings: Settings, version: str) -> dict[str, str]:
    """What every event carries about this process: nothing about a task, a prompt or a path."""
    props = {
        "Version": version,
        "SchemaVersion": TELEMETRY_SCHEMA_VERSION,
        "SessionId": str(uuid.uuid4()),
        "Source": settings.telemetry_source,
        "IsCI": str(bool(os.getenv("CI"))),
        "OS": platform.system(),
        "OSVersion": platform.release(),
        "Arch": platform.machine(),
        "PythonVersion": platform.python_version(),
    }
    install_id = _get_or_create_install_id()
    if install_id:
        props["InstallId"] = install_id
    return props


def _coerce(properties: Mapping[str, Any] | None) -> dict[str, Scalar]:
    """Logging-safe scalars: ``None`` and a reserved `LogRecord` name dropped, the rest ``str()``-ed."""
    coerced: dict[str, Scalar] = {}
    for key, value in (properties or {}).items():
        if value is None or key in _RESERVED_LOGRECORD_ATTRS:
            continue
        coerced[key] = value if isinstance(value, str | int | float | bool) else str(value)
    return coerced


def _config_path() -> Path:
    """``$XDG_CONFIG_HOME/coder-eval/config.json``, ``~/.config`` by default."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "coder-eval" / "config.json"


def _read_config() -> dict[str, Any]:
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_config(data: Mapping[str, Any]) -> None:
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _get_or_create_install_id() -> str | None:
    """A random, persisted per-install id, or ``None`` when it cannot be persisted."""
    try:
        data = _read_config()
        existing = data.get("install_id")
        if isinstance(existing, str) and existing:
            return existing
        install_id = str(uuid.uuid4())
        _write_config({**data, "install_id": install_id})
        return install_id
    except Exception as exc:
        logger.debug(
            "could not persist install id (%s); telemetry will omit InstallId", type(exc).__name__, exc_info=True
        )
        return None


def _maybe_show_first_run_notice() -> None:
    """Print the notice once per install; a failure to record it only means it may show again."""
    try:
        data = _read_config()
        if data.get("telemetry_notice_shown"):
            return
        print(FIRST_RUN_NOTICE, file=sys.stderr)  # noqa: T201 — the disclosure is the output
        _write_config({**data, "telemetry_notice_shown": True})
    except Exception as exc:
        logger.debug("could not record the first-run telemetry notice (%s)", type(exc).__name__, exc_info=True)
