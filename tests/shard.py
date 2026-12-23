"""The ``--shard I/N`` option: keep one of N disjoint parts of the collected tests.

CI runs the unit suite and the docker suite on several runners (ADR 0020#ci-gate-runs-parallel).
``I`` is 0-based. A test is in shard ``I`` when the CRC-32 of its node id without the
``[parameters]``, modulo ``N``, is ``I``. So all the cases of one test function run in one session,
and a session gate over them, such as the reach floor of ``tests/conftest.py``, still sees each
case. The root ``conftest.py`` registers this module as a plugin.
"""

from __future__ import annotations

import argparse
import re
import zlib

import pytest


_SHARD = re.compile(r"(?P<index>0|[1-9][0-9]*)/(?P<count>[1-9][0-9]*)")


def parse_shard(value: str) -> tuple[int, int]:
    found = _SHARD.fullmatch(value)
    if found is None or int(found["index"]) >= int(found["count"]):
        raise argparse.ArgumentTypeError(f"{value!r} is not I/N with 0 <= I < N")
    return int(found["index"]), int(found["count"])


def shard_of(nodeid: str, count: int) -> int:
    """The 0-based shard of a node id; its parameters do not count."""
    return zlib.crc32(nodeid.partition("[")[0].encode("utf-8")) % count


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        type=parse_shard,
        default=None,
        metavar="I/N",
        help="keep shard I (0-based) of N of the collected tests",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard: tuple[int, int] | None = config.getoption("--shard")
    if shard is None:
        return
    index, count = shard
    kept: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        (kept if shard_of(item.nodeid, count) == index else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept
