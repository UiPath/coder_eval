"""A third-party harness kind, ``byoa-demo``, that reaches coder-eval only through its entry point.

The package is outside ``harnesses/`` and is never a workspace member: ``uv pip install -e`` of this
directory is the only wiring. It subclasses the built-in Claude harness, so a live turn proves that
an installed ``coder_eval.harnesses`` entry point is found, validated and driven, and that a config
field of its own (``demo_label``) plans.
"""

from typing import ClassVar, Literal

from coder_eval.spi import BaseAgentConfig
from coder_eval_claude.config import ClaudeCodeAgentConfig
from coder_eval_claude.harness import ClaudeHarness


class DemoAgentConfig(ClaudeCodeAgentConfig):
    type: Literal["byoa-demo"] = "byoa-demo"  # type: ignore[assignment]
    demo_label: str = "byoa"


class DemoHarness(ClaudeHarness):
    kind: ClassVar[str] = "byoa-demo"
    config_model: ClassVar[type[BaseAgentConfig]] = DemoAgentConfig
