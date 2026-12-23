"""The load-time check every authored criterion regex goes through.

A stdlib-only leaf, so :mod:`coder_eval.schema.inputs.cli_match` and the ``criteria`` package can
both import it without a cycle.
"""

from __future__ import annotations

import re


def require_regex(pattern: str, flags: int, what: str) -> None:
    """Refuse a pattern that does not compile with ``flags``, and refuse ``re.DEBUG`` in ``flags``.

    Raises:
        ValueError: it does not compile, or ``flags`` holds ``re.DEBUG``; the message names
            ``what`` and the flags.
    """
    if flags & re.DEBUG:
        raise ValueError(f"{what} sets re.DEBUG ({int(re.DEBUG)}) in flags={flags}; remove it")
    try:
        re.compile(pattern, flags)
    except (re.error, ValueError, OverflowError) as exc:
        raise ValueError(f"{what} is not a valid regex with flags={flags}: {exc}") from exc
