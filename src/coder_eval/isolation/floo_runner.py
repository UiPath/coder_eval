"""Run a single task inside a fresh Floo sandbox.

Remote counterpart of :class:`~coder_eval.isolation.docker_runner.DockerRunner`
for ``driver: floo``: the same staged ``task.yaml`` + ``context.json`` contract
and the same in-sandbox ``coder-eval _run-task-internal`` entry point, but the
worker is a Floo sandbox created through the optional ``floo-sandbox`` SDK
instead of a local Docker container. Inputs are uploaded with the sandbox
filesystem API, the entry point runs via ``Sandbox.exec``, and the output
directory (``task.json`` plus artifacts) is downloaded back into ``run_dir``
before the sandbox is terminated.

Differences from the docker driver, by design:

- The image must already exist in a registry Floo can pull
  (``sandbox.floo.image``); there is no Dockerfile build or local-image path.
- No bind mounts: task dir / reference copies are uploaded, and only the
  output directory comes back. Plugin mounts, ``extra_mounts``, the lean
  ``~/.claude`` copy, and docker ``working_dir`` alignment are not supported.
- ``network: llm_only`` has no equivalent; ``sandbox.floo.egress_allowlist``
  restricts outbound domains through Floo's own allowlist instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from coder_eval.isolation.docker_runner import (
    CONTAINER_ENTRYPOINT,
    HEARTBEAT_FILENAME,
    HEARTBEAT_INTERVAL_SECONDS,
    DockerRunner,
    _sanitize_container_name_component,
)
from coder_eval.isolation.egress import forwarded_env_names
from coder_eval.isolation.errors import DockerRunError
from coder_eval.models import (
    CONTAINER_INPUT_DIR,
    CONTAINER_OUTPUT_DIR,
    CONTAINER_REFERENCE_DIR,
    CONTAINER_TASK_DIR,
    IN_CONTAINER_ENV,
    EvaluationResult,
)
from coder_eval.path_utils import DOCKER_LOG_FILENAME, TASK_JSON_FILENAME, rmtree_restrictive
from coder_eval.streaming.callbacks import safe_emit
from coder_eval.streaming.wire import deserialize_event, has_prefix


if TYPE_CHECKING:
    from coder_eval.models import FlooDriverConfig


logger = logging.getLogger(__name__)

# Headroom over limits.timeout for sandbox create/upload/download around the
# entry point, whose own exec timeout is limits.timeout.
_LIFETIME_HEADROOM_SECONDS = 600


class FlooRunError(DockerRunError):
    """A Floo sandbox dispatch failed before producing a usable ``task.json``.

    Subclasses :class:`DockerRunError` so the batch dispatcher's error
    handling (synthetic ERROR record, ``build_error_result``) applies unchanged.
    """


def _load_sdk() -> Any:
    """Import the optional ``floo-sandbox`` SDK, with an install hint."""
    try:
        import floo_sandbox
    except ImportError as exc:
        raise FlooRunError(
            "driver: floo needs the floo-sandbox SDK: install it with `pip install 'coder-eval[floo]'`."
        ) from exc
    return floo_sandbox


def _require_api_key(cfg: FlooDriverConfig) -> None:
    """Fail before creating anything when the Floo API key is absent.

    The SDK reads ``FLOO_API_KEY`` itself; a differently named
    ``api_key_env`` is copied across for this process.
    """
    key = os.environ.get(cfg.api_key_env)
    if not key:
        raise FlooRunError(
            f"driver: floo needs a Floo API key in ${cfg.api_key_env} (set sandbox.floo.api_key_env "
            + "to read it from a differently named variable)."
        )
    if cfg.api_key_env != "FLOO_API_KEY":
        os.environ["FLOO_API_KEY"] = key


def _upload_tree(filesystem: Any, local: Path, remote: str) -> None:
    """Upload every regular file under ``local`` to ``remote`` (symlinks skipped)."""
    filesystem.make_directory(remote)
    for path in sorted(local.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(local).as_posix()
        filesystem.copy_from_local(path, f"{remote}/{rel}")


def _download_tree(filesystem: Any, remote: str, local: Path) -> None:
    """Download ``remote`` recursively into ``local``; missing dirs are empty."""
    try:
        entries = filesystem.list_files(remote)
    except Exception:  # noqa: BLE001 - a sandbox that died early has no output dir
        logger.warning("Floo sandbox has no %s to download", remote)
        return
    local.mkdir(parents=True, exist_ok=True)
    for entry in entries:
        target = local / entry.name
        if entry.is_dir():
            _download_tree(filesystem, entry.path, target)
        elif entry.is_file():
            with contextlib.suppress(Exception):
                filesystem.copy_to_local(entry.path, target)


class FlooRunner(DockerRunner):
    """Spawns a per-task Floo sandbox and reconstructs the EvaluationResult.

    Reuses DockerRunner's staging (``_stage_inputs``, task-dir/reference
    copies) and result parsing (``_parse_result_or_raise``) so the
    host-to-worker contract, including the contract echo, is identical.
    Detached grading (``prior_result`` / ``grade_workspace``) is not
    supported and is refused in :meth:`run`.
    """

    @property
    def _floo_config(self) -> FlooDriverConfig:
        return self.rt.task.sandbox.floo

    def _sandbox_env(self) -> dict[str, str]:
        """Host variables forwarded into the sandbox, plus the framework markers.

        Same allowlist as docker (``sandbox.docker.env_passthrough``), minus
        the Floo API key itself: the agent must never see the credential that
        created its sandbox.
        """
        env = {name: os.environ[name] for name in forwarded_env_names(self.rt.task) if name in os.environ}
        env.pop("FLOO_API_KEY", None)
        env.pop(self._floo_config.api_key_env, None)
        env[IN_CONTAINER_ENV] = "1"
        env["TELEMETRY_ENABLED"] = "false"
        return env

    def _create_sandbox(self, sdk: Any) -> Any:
        cfg = self._floo_config
        limits = self._limits
        app = sdk.App.lookup(cfg.app_name, create_if_missing=True)
        return sdk.Sandbox.create(
            app=app,
            image=sdk.Image.from_registry(cfg.image),
            env=self._sandbox_env(),
            timeout=limits.timeout + _LIFETIME_HEADROOM_SECONDS,
            cpu=limits.max_cpus,
            memory=(limits.max_memory_mb / 1024) if limits.max_memory_mb else None,
            block_network=cfg.network == "none",
            outbound_domain_allowlist=list(cfg.egress_allowlist) or None,
        )

    async def _heartbeat(self, filesystem: Any) -> None:
        """Keep the in-sandbox host-heartbeat watchdog fed (see docker_runner)."""
        counter = 0
        while True:
            counter += 1
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    filesystem.write_text, str(counter), f"{CONTAINER_OUTPUT_DIR}/{HEARTBEAT_FILENAME}"
                )
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    def _exec_entrypoint(self, sandbox: Any, *, task_dir: bool) -> int:
        """Run the entry point, streaming stdout lines to the log and callback."""
        argv = [CONTAINER_ENTRYPOINT]
        if self.verbose:
            argv.append("-v")
        argv += ["--output", CONTAINER_OUTPUT_DIR]
        if task_dir:
            argv += ["--task-dir", CONTAINER_TASK_DIR]
        proc = sandbox.exec(*argv, timeout=self._limits.timeout)
        log_path = self.rt.run_dir / DOCKER_LOG_FILENAME
        with log_path.open("w", encoding="utf-8") as log_fh:
            for line in proc.stdout:
                text = line.rstrip("\n")
                if has_prefix(text):
                    event = deserialize_event(text)
                    if event is not None:
                        safe_emit(self.stream_callback, event)
                        continue
                log_fh.write(text + "\n")
                log_fh.flush()
            for line in proc.stderr:
                log_fh.write(line if line.endswith("\n") else line + "\n")
        return proc.wait()

    async def run(self) -> EvaluationResult:
        """Run the task in a Floo sandbox and return the parsed EvaluationResult."""
        if self.prior_result is not None or self.grade_workspace is not None:
            raise FlooRunError("driver: floo does not support detached grading; grade with driver: docker.")
        if self.rt.task.agent is not None and self.rt.task.agent.plugins:
            raise FlooRunError("driver: floo does not support agent.plugins mounts; use driver: docker.")
        cfg = self._floo_config
        sdk = _load_sdk()
        _require_api_key(cfg)
        await asyncio.to_thread(self.rt.run_dir.mkdir, parents=True, exist_ok=True)

        safe_id = _sanitize_container_name_component(self.rt.task.task_id)
        staging = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix=f"coder_eval_floo_{safe_id}_"))
        input_dir = staging / "input"
        await asyncio.to_thread(input_dir.mkdir)
        sandbox: Any = None
        heartbeat_task: asyncio.Task[None] | None = None
        try:
            await self._stage_inputs(input_dir)
            await asyncio.to_thread(self._prepare_reference_mount, staging)
            await asyncio.to_thread(self._prepare_task_dir_mount, staging)

            sandbox = await asyncio.to_thread(self._create_sandbox, sdk)
            logger.info("Running task '%s' in Floo sandbox %s", self.rt.task.task_id, sandbox.object_id)
            filesystem = sandbox.filesystem
            await asyncio.to_thread(filesystem.make_directory, CONTAINER_OUTPUT_DIR)
            await asyncio.to_thread(_upload_tree, filesystem, input_dir, CONTAINER_INPUT_DIR)
            if self._task_dir_mount_src is not None:
                await asyncio.to_thread(_upload_tree, filesystem, self._task_dir_mount_src, CONTAINER_TASK_DIR)
            if self._reference_mount_src is not None:
                await asyncio.to_thread(_upload_tree, filesystem, self._reference_mount_src, CONTAINER_REFERENCE_DIR)

            heartbeat_task = asyncio.create_task(self._heartbeat(filesystem))
            try:
                returncode = await asyncio.to_thread(
                    self._exec_entrypoint, sandbox, task_dir=self._task_dir_mount_src is not None
                )
            finally:
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
                heartbeat_task = None

            await asyncio.to_thread(_download_tree, filesystem, CONTAINER_OUTPUT_DIR, self.rt.run_dir)
            log_path = self.rt.run_dir / DOCKER_LOG_FILENAME
            return await self._parse_result_or_raise(self.rt.run_dir, returncode, log_path)
        except FlooRunError:
            raise
        except Exception as exc:
            error = FlooRunError(f"Floo sandbox run failed: {type(exc).__name__}: {exc}")
            await self._write_synthetic_task_json(self.rt.run_dir / TASK_JSON_FILENAME, error)
            raise error from exc
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
            if sandbox is not None:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(sandbox.terminate)
            await asyncio.to_thread(rmtree_restrictive, staging)
