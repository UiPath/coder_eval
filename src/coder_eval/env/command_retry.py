"""A build command or a docker client call, run again after a failure with the policy's backoff."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable

from coder_eval.env.protocol import why_failed
from coder_eval.kernel.retry import RetryPolicy, backoff_delay_s
from coder_eval.schema.records.execution import CommandResult


logger = logging.getLogger(__name__)


def _failed(result: CommandResult) -> bool:
    return result.exit_code != 0


async def retry_command(
    run: Callable[[], Awaitable[CommandResult]],
    *,
    policy: RetryPolicy,
    what: str,
    retryable: Callable[[CommandResult], bool] = _failed,
    before_retry: Callable[[], Awaitable[None]] | None = None,
    jitter: Callable[[], float] = random.random,  # noqa: S311 — retry jitter is scheduling, not a secret
) -> CommandResult:
    """Call ``run`` until a result is not ``retryable`` or ``policy.max_retries`` retries are spent.

    The default ``retryable`` is a non-zero exit, and a timeout (``exit_code`` ``None``) is one.
    Before each retry it logs one warning that names ``what`` and the reason, awaits
    ``before_retry`` when given, then waits `backoff_delay_s` with the drawn ``jitter``. It returns
    the last result and raises only what ``run`` or ``before_retry`` raises, so the caller keeps its
    own error for a failure.
    """
    result = await run()
    retries_made = 0
    while retryable(result) and retries_made < policy.max_retries:
        delay = backoff_delay_s(policy, retries_made, jitter_fraction=jitter())
        retries_made += 1
        logger.warning(
            "%s failed (%s); retry %d of %d in %.1fs", what, why_failed(result), retries_made, policy.max_retries, delay
        )
        if before_retry is not None:
            await before_retry()
        await asyncio.sleep(delay)
        result = await run()
    return result
