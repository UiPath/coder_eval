"""What a run is allowed to do, decided before anything runs: the refusals and the admission.

`admit` probes the LiteLLM proxy when an agent runs, refuses what the options cannot run, writes
the plan, retires the error rows that `--retry-errors` runs again, and reads each entry's status
once, so the start line, the counts and what each replicate does cannot disagree.
"""

from __future__ import annotations

import http.client
import logging
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from urllib.parse import urlsplit, urlunsplit

from coder_eval.env.protocol import DOCKER_HOST_ALIAS
from coder_eval.pipeline.evaluate import GradeRequest
from coder_eval.pipeline.options import GRADE_ONLY, RunOptions, RunPhase
from coder_eval.pipeline.resume import Decision, decide
from coder_eval.pipeline.run_layout import RunStoreError
from coder_eval.pipeline.run_store import RunStore
from coder_eval.pipeline.session import Session
from coder_eval.pipeline.store_status import Pending, StoreStatus
from coder_eval.resolve.routes import direct_evaluation_calls
from coder_eval.schema.inputs.enums import ApiBackend
from coder_eval.schema.inputs.routing import LiteLLMRoute
from coder_eval.schema.records.common import ReplicateKey
from coder_eval.schema.records.plan import Plan
from coder_eval.schema.status import ERROR_BUCKETS


logger = logging.getLogger(__name__)

PROXY_PROBE_SECONDS = 5
"""How long the LiteLLM liveness probe waits for any answer before the run is refused."""


class RunRefusedError(ValueError):
    """The plan cannot run under these options. Refused before anything is written."""


def refuse_ungradable(plan: Plan, phases: frozenset[RunPhase]) -> None:
    """A simulated dialog checks its criteria between turns, so it cannot run without grading.

    Raises:
        RunRefusedError: the phases leave out ``grade`` and a planned task is a dialog.
    """
    if "grade" in phases:
        return
    dialogs = sorted({entry.key.task_id for entry in plan.tasks if entry.task is not None and entry.task.simulated})
    if dialogs:
        raise RunRefusedError(
            f"`execute` grades nothing, and a simulated dialog checks its criteria between turns: {dialogs}. "
            + "Run them with `coder-eval run`."
        )


REFUSED_TASKS_SHOWN = 5
"""How many task ids a refusal names before it counts the rest."""


def refuse_keyless_direct_routes(plan: Plan, session: Session, phases: frozenset[RunPhase]) -> None:
    """An evaluation call on a direct route cannot run on a host with no ``ANTHROPIC_API_KEY``.

    Only a run that executes is checked: the simulator always, the judge when the run grades.

    Raises:
        RunRefusedError: a planned simulator, or a judge of a grading run, is direct and the key is unset.
    """
    if session.settings.anthropic_api_key or "execute" not in phases:
        return
    asked = {"simulator", "judge"} if "grade" in phases else {"simulator"}
    found = [(entry.key.task_id, asked.intersection(direct_evaluation_calls(entry))) for entry in plan.tasks]
    ids = sorted({task_id for task_id, calls in found if calls})
    if not ids:
        return
    calls = " and ".join(sorted(set().union(*(calls for _, calls in found))))
    shown = ", ".join(ids[:REFUSED_TASKS_SHOWN])
    more = f" and {len(ids) - REFUSED_TASKS_SHOWN} more" if len(ids) > REFUSED_TASKS_SHOWN else ""
    backend = session.settings.api_backend
    evaluation = session.settings.evaluation_backend
    named = f"EVALUATION_BACKEND={evaluation.value}" if evaluation is not None else f"API_BACKEND={backend.value}"
    bedrock = (
        "set AWS_BEARER_TOKEN_BEDROCK and AWS_REGION, so the evaluation calls go to Bedrock"
        if evaluation is None and backend is ApiBackend.LITELLM
        else "set EVALUATION_BACKEND=bedrock with AWS_BEARER_TOKEN_BEDROCK, AWS_REGION and BEDROCK_MODEL"
    )
    raise RunRefusedError(
        f"the {calls} route of {shown}{more} is direct ({named}) "
        + f"and this host has no ANTHROPIC_API_KEY. Set ANTHROPIC_API_KEY, or {bedrock}."
    )


def refuse_workspace_dir(plan: Plan, options: RunOptions) -> None:
    """``--workspace-dir`` names one directory, so it takes exactly one local task.

    Raises:
        RunRefusedError: more or fewer than one entry is planned, or the one entry runs in docker.
    """
    if options.workspace_dir is None:
        return
    if len(plan.tasks) != 1:
        raise RunRefusedError(
            f"--workspace-dir requires exactly one resolved task; got {len(plan.tasks)}. "
            + "It names a single in-place directory every task would otherwise collide on."
        )
    if plan.tasks[0].driver == "docker":
        raise RunRefusedError(
            "--workspace-dir is not for sandbox.driver: docker tasks -- the docker driver already "
            + "aligns automatically via sandbox.docker.working_dir."
        )


def refuse_dead_proxy(plan: Plan, session: Session) -> None:
    """A plan with a LiteLLM agent route starts only when the proxy answers.

    Any HTTP status means the proxy is up. A connection error, a timeout, a malformed URL or a
    non-HTTP answer means it is down. The probe ignores ``HTTP_PROXY``. A plan with no LiteLLM
    agent route, or no proxy URL, probes nothing. The probe does not follow a redirect, and it
    drops the userinfo, the query and the fragment of the base URL.

    Raises:
        RunRefusedError: the proxy did not answer ``GET <base>/health/liveliness``.
    """
    base = session.settings.litellm_base_url
    if not base or not any(isinstance(entry.routes.agent, LiteLLMRoute) for entry in plan.tasks):
        return
    parts = urlsplit(base.rstrip("/"))
    netloc = parts.netloc.rpartition("@")[2]
    bare = parts._replace(netloc=netloc, query="", fragment="")
    url = urlunsplit(bare._replace(path=f"{parts.path}/health/liveliness"))
    error = _probe_error(url)
    if error is None:
        return
    hint = (
        f" From the host, use {urlunsplit(bare._replace(netloc='localhost' + netloc[len(DOCKER_HOST_ALIAS) :]))};"
        + " a docker agent gets the container URL automatically."
        if parts.hostname == DOCKER_HOST_ALIAS
        else ""
    )
    raise RunRefusedError(
        f"the LiteLLM proxy does not answer at {url}: {error}. "
        + "Start it (tools/litellm_proxy/start-litellm.sh) or change LITELLM_BASE_URL."
        + hint
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: object, **__: object) -> None:
        return None


def _probe_error(url: str) -> str | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        opener.open(url, timeout=PROXY_PROBE_SECONDS).close()
    except urllib.error.HTTPError:
        return None
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        return str(exc) or type(exc).__name__
    return None


@dataclass(frozen=True)
class Admission:
    """A plan the options accept, with what `run` will do with each entry and, for `GRADE_ONLY`,
    how to grade each requested key.

    Only `admit` builds one, for one `run` call: each replicate acts on its decision here, so the
    start line, the counts and the action cannot disagree. A decision is ``None`` for an entry
    whose status the store refused to read; `run` still tries that entry, and its own replicate
    logs why it could not be run.
    """

    plan: Plan
    options: RunOptions
    store: RunStore
    decisions: Mapping[ReplicateKey, Decision | None]
    requests: Mapping[ReplicateKey, GradeRequest] = field(default_factory=dict)


def _retire_error_row(store: RunStore, key: ReplicateKey, status: StoreStatus) -> bool:
    """Retire a finished row in an error bucket, for `--retry-errors`; answer whether it was.

    Raises:
        RunStoreError: the store refused the row read or the move.
    """
    if isinstance(status, Pending):
        return False
    category = store.row(key).category
    if category not in ERROR_BUCKETS:
        return False
    try:
        kept = store.retire(key)
    except RunStoreError as exc:
        logger.warning("%s ended in %s and is not run again: %s", key, category, exc)
        raise
    logger.info("%s ended in %s; its records are kept at %s and it runs again", key, category, kept)
    return True


def admit(
    plan: Plan,
    options: RunOptions,
    store: RunStore,
    session: Session,
    *,
    requests: Mapping[ReplicateKey, GradeRequest] = MappingProxyType({}),
) -> Admission:
    """Probe the proxy when an agent runs, refuse what the options cannot run, write the plan, and
    read each entry's status once.

    With `--retry-errors` it retires each finished row in an error bucket (`RunStore.retire`: the
    directory move and the row's not-started line), so that row is a plain ``execute``; those are
    its only writes besides the plan.

    A `GRADE_ONLY` admission (`evaluate`) takes the stored plan: it writes nothing, probes no proxy,
    and skips every entry with no request; a requested entry whose status the store refused to read
    goes to the grade arm, which records the refusal.

    Raises:
        RunRefusedError: the proxy is dead, an evaluation call needs a key this host lacks, or the
            options refuse this plan; nothing was written.
        RunStoreError: the run directory holds a different plan, a variant or task id names a run file, or a
            stored grade does not read (`RunStore.check_grades`); no row was retired.
    """
    if "execute" in options.phases:
        refuse_dead_proxy(plan, session)
    refuse_ungradable(plan, options.phases)
    refuse_keyless_direct_routes(plan, session, options.phases)
    refuse_workspace_dir(plan, options)
    grade_only = options.phases == GRADE_ONLY
    if not grade_only:
        store.write_plan(plan)
        store.check_grades()
    decisions: dict[ReplicateKey, Decision | None] = {}
    for entry in plan.tasks:
        if grade_only and entry.key not in requests:
            decisions[entry.key] = "skip"
            continue
        try:
            status = store.status(entry.key)
            if options.retry_errors and _retire_error_row(store, entry.key, status):
                status = Pending()
            decisions[entry.key] = decide(status, options.phases)
        except RunStoreError:
            decisions[entry.key] = "grade" if grade_only else None
    return Admission(plan, options, store, decisions, requests)
