"""``CoderEvalAgent``: coder-eval as a Harbor agent, ``harbor run -a coder_eval_harbor.agent:CoderEvalAgent``.

It runs ``coder-eval execute`` inside the trial container, against the agent-phase task and the
identity experiment a ``coder-eval export`` baked into the image, and writes the run into
Harbor's agent log directory. ``--format harbor`` puts the run's ``trajectory.json`` at that
directory's root, where Harbor and ``populate_context_post_run`` read it. The workspace is
``"$(pwd)"``: Harbor starts the agent and the verifier in the image's working directory.
"""

# pyright: reportMissingTypeStubs=false
# harbor ships no py.typed; pyright reads its annotations from the source.

from __future__ import annotations

import importlib.metadata
import shlex
from typing import TYPE_CHECKING, ClassVar, override

from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent

from coder_eval.spi import AGENT_EXPERIMENT_YAML, AGENT_TASK_YAML, Trajectory


if TYPE_CHECKING:
    from harbor.environments.base import BaseEnvironment
    from harbor.models.agent.context import AgentContext


class CoderEvalAgent(BaseInstalledAgent):
    """Runs coder-eval's own agent loop as a Harbor agent."""

    capabilities: ClassVar[AgentCapabilities] = AgentCapabilities(atif=True)

    @staticmethod
    @override
    def name() -> str:
        return "coder-eval"

    @override
    def version(self) -> str:
        return importlib.metadata.version("coder-eval")

    @override
    async def install(self, environment: BaseEnvironment) -> None:
        """Nothing to install: the exported image already holds the coder-eval it was built for."""

    @override
    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        """Run ``coder-eval execute`` in the container; the task already carries the prompt."""
        del instruction, context
        run_dir = self.environment_logs_dir.as_posix()
        command = (
            f"coder-eval execute {shlex.quote(AGENT_TASK_YAML)} -e {shlex.quote(AGENT_EXPERIMENT_YAML)} "
            + f'--format harbor --run-dir {shlex.quote(run_dir)} --workspace-dir "$(pwd)"'
        )
        await self._exec(environment, command)

    @override
    def populate_context_post_run(self, context: AgentContext) -> None:
        """Fill the token and cost totals from ``trajectory.json``; never fatal to the trial."""
        trajectory_path = self.logs_dir / "trajectory.json"
        if not trajectory_path.is_file():
            self.logger.debug("No trajectory.json at %s; coder-eval execute may have failed", trajectory_path)
            return
        try:
            trajectory = Trajectory.model_validate_json(trajectory_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            self.logger.warning(
                "cannot read %s (%s); the trial's token and cost totals stay unset",
                trajectory_path,
                type(error).__name__,
            )
            return
        metrics = trajectory.final_metrics
        if metrics is None:
            return
        context.cost_usd = metrics.total_cost_usd
        context.n_input_tokens = metrics.total_prompt_tokens
        context.n_cache_tokens = metrics.total_cached_tokens
        context.n_output_tokens = metrics.total_completion_tokens
