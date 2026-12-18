"""The gate: a judge of a migrated 0.12.7 codex replicate sees the answer the old judge saw.

The old codex records keep the agent's text in ``agent_output`` and have ``result_summary: null``,
and the old judge read ``agent_output`` for both the agent-output block and each dialog pair. The
record goes through ``records_from_legacy``, as ``migrate`` reads it, into the judge context.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.ignore import effective_ignore_patterns
from coder_eval.env.local import LocalEnvironment
from coder_eval.env.protocol import EnvSpec
from coder_eval.env.workspace import EnvWorkspace
from coder_eval.grading.judge_context import build_judge_context, truncate
from coder_eval.pipeline.legacy.reader import records_from_legacy
from coder_eval.schema.inputs.criteria import LLMJudgeCriterion
from coder_eval.schema.inputs.enums import PreservationMode
from coder_eval.schema.inputs.sandbox import SandboxConfig
from coder_eval.schema.records.common import ReplicateKey


REPLICATE = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "legacy"
    / "runs"
    / "final-codex-retry"
    / "default"
    / "live_parallel_codex"
    / "00"
)
MAX_FILE_CHARS = 20_000


async def test_the_judge_sees_the_old_agent_output(tmp_path: Path) -> None:
    old = json.loads((REPLICATE / "task.json").read_text(encoding="utf-8"))
    iterations = old["iterations"]
    assert [it["result_summary"] for it in iterations] == [None]
    key = ReplicateKey(variant_id="default", task_id="live_parallel_codex", replicate=0)
    records = records_from_legacy(old, row=None, run_id="final-codex-retry", key=key)
    env = LocalEnvironment(
        EnvSpec(
            workspace=tmp_path / "ws",
            preservation=PreservationMode.NONE,
            sandbox=SandboxConfig(),
            task_id="grading",
            capture_ignore=frozenset(),
            environ={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path / "home")},
        )
    )
    await env.start()
    try:
        build = WorkspaceBuild(root=env.workspace_root, scratch=env.scratch_root, ignore=effective_ignore_patterns())
        criterion = LLMJudgeCriterion(
            description="judge",
            prompt="grade",
            include_agent_output=True,
            include_dialog=True,
            max_file_chars=MAX_FILE_CHARS,
        )
        ctx = await build_judge_context(
            criterion,
            EnvWorkspace(env, build),
            include_reference=False,
            reference_dir=None,
            trajectory=records.trajectory,
        )
    finally:
        await env.stop()
    assert iterations[-1]["agent_output"]
    assert ctx.agent_output == truncate(iterations[-1]["agent_output"], MAX_FILE_CHARS)
    assert [turn.reply for turn in ctx.dialog] == [truncate(it["agent_output"], MAX_FILE_CHARS) for it in iterations]
