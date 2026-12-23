"""The fake judge kind's adapter: its turn ends when the host closes it or stops it.

`FakeJudgeHarness.during` plays the judge's script on the host, then sends the ``close``.
"""

import asyncio

from coder_eval_adapter import base


class JudgeAdapter(base.Adapter):
    async def run_turn(self, turn: base.Turn) -> None:
        ends = [asyncio.ensure_future(turn.close.wait()), asyncio.ensure_future(turn.stop.wait())]
        try:
            await asyncio.wait(ends, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for end in ends:
                end.cancel()


ADAPTER = JudgeAdapter
