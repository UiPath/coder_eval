"""The plugin SPI: every name a harness, criterion or environment package imports.

A package outside this one imports this module and nothing else of `coder_eval`, so every
name here is a promise. A name is here exactly when a plugin, a plugin's test or the third-party
example imports it; `tests/test_spi.py` derives that set from their sources and holds the rule both
ways.
"""

from coder_eval.env.build import WorkspaceBuild
from coder_eval.env.protocol import Environment
from coder_eval.grading.agent_judge import JUDGE_TIMED_OUT, prune_tree, run_agent_judge
from coder_eval.grading.checkers import Evidence, result, scored_zero, unrunnable
from coder_eval.grading.commands import command_detail
from coder_eval.grading.judge import JudgeVerdict
from coder_eval.grading.registry import CriterionEntry
from coder_eval.harness.base import AdapterHarness, CliHarness
from coder_eval.harness.launch import AdapterLaunch, CliLaunch, FollowedFile, LaunchSpec
from coder_eval.harness.protocol import (
    InProcessTool,
    PreflightProblem,
    probe_executable,
    version_number,
)
from coder_eval.harness.session import AdapterTurn
from coder_eval.kernel.base_url import base_url_problem
from coder_eval.kernel.cancel import finished
from coder_eval.kernel.cost_tag import CostTag
from coder_eval.kernel.entry_points import SPI_VERSION
from coder_eval.kernel.errors import JudgeInfrastructureError, cut_head, kind_for_http_status
from coder_eval.kernel.facts import (
    ContextCompacted,
    CostReported,
    Fact,
    FactBlock,
    GenerationEnded,
    GenerationStarted,
    HarnessApplied,
    HarnessError,
    JsonLineDecoder,
    ModelTurnStarted,
    ProviderRetried,
    Refusal,
    SessionId,
    SubagentStarted,
    TextDelta,
    ToolEnded,
    ToolStarted,
    TurnEnded,
    UsageTotal,
    counted_turn_end,
    sequenced,
    text_then_tool_blocks,
)
from coder_eval.kernel.llm.transport import ToolSpec
from coder_eval.kernel.pricing import ModelPricing, builtin_rates, price_turn, register_pricing, total_cost
from coder_eval.kernel.stored_line import (
    as_object,
    fresh_input,
    json_object,
    permission_status,
    refusal_status,
    renamed_args,
    text_field,
    token_count,
    usd_amount,
)
from coder_eval.kernel.timing import at_epoch_ms, epoch_stamp
from coder_eval.kernel.toml_text import toml_string
from coder_eval.schema.inputs.agent_config import (
    BaseAgentConfig,
    SettingSource,
    SystemPromptMode,
)
from coder_eval.schema.inputs.container_paths import (
    AGENT_EXPERIMENT_YAML,
    AGENT_TASK_YAML,
    REFERENCE_DIR_VAR,
    needs_staged_reference,
    vendor_mount_point,
)
from coder_eval.schema.inputs.criteria import AgentJudgeCriterion, BaseSuccessCriterion
from coder_eval.schema.inputs.enums import CANONICAL_TOOL_NAMES, PERMISSION_RULE, ApiBackend, PermissionMode
from coder_eval.schema.inputs.finite import FiniteFloat
from coder_eval.schema.inputs.harness_contract import (
    Enforcement,
    HarnessContract,
    TimingBasis,
    ToolNameMap,
    UsageGranularity,
    VersionRange,
)
from coder_eval.schema.inputs.limits import RunLimits
from coder_eval.schema.inputs.routing import (
    BEDROCK_REGION_PREFIXES,
    ApiRoute,
    BedrockRoute,
    DirectRoute,
    LiteLLMRoute,
    to_bedrock_inference_profile,
)
from coder_eval.schema.records.atif import Trajectory
from coder_eval.schema.records.common import (
    AgentErrorCategory,
    AttemptOutcome,
    BucketExpectation,
    Cost,
    ErrorCategory,
    Measured,
    Outcome,
    ReplicateKey,
    Usage,
    sum_usage,
)
from coder_eval.schema.records.execution import CommandResult
from coder_eval.schema.records.extension import (
    Applied,
    Block,
    ObservationStatus,
    ProviderRetry,
    Requested,
)
from coder_eval.schema.records.grade import CommandDetail, CriterionResult, JudgeDetail, PluginDetail
from coder_eval.schema.records.stream import HarnessLine, HarnessSource
from coder_eval.schema.settings import CREDENTIAL, HarnessSettings, Settings


__all__ = [
    "AGENT_EXPERIMENT_YAML",
    "AGENT_TASK_YAML",
    "BEDROCK_REGION_PREFIXES",
    "CANONICAL_TOOL_NAMES",
    "CREDENTIAL",
    "JUDGE_TIMED_OUT",
    "PERMISSION_RULE",
    "REFERENCE_DIR_VAR",
    "SPI_VERSION",
    "AdapterHarness",
    "AdapterLaunch",
    "AdapterTurn",
    "AgentErrorCategory",
    "AgentJudgeCriterion",
    "ApiBackend",
    "ApiRoute",
    "Applied",
    "AttemptOutcome",
    "BaseAgentConfig",
    "BaseSuccessCriterion",
    "BedrockRoute",
    "Block",
    "BucketExpectation",
    "CliHarness",
    "CliLaunch",
    "CommandDetail",
    "CommandResult",
    "ContextCompacted",
    "Cost",
    "CostReported",
    "CostTag",
    "CriterionEntry",
    "CriterionResult",
    "DirectRoute",
    "Enforcement",
    "Environment",
    "ErrorCategory",
    "Evidence",
    "Fact",
    "FactBlock",
    "FiniteFloat",
    "FollowedFile",
    "GenerationEnded",
    "GenerationStarted",
    "HarnessApplied",
    "HarnessContract",
    "HarnessError",
    "HarnessLine",
    "HarnessSettings",
    "HarnessSource",
    "InProcessTool",
    "JsonLineDecoder",
    "JudgeDetail",
    "JudgeInfrastructureError",
    "JudgeVerdict",
    "LaunchSpec",
    "LiteLLMRoute",
    "Measured",
    "ModelPricing",
    "ModelTurnStarted",
    "ObservationStatus",
    "Outcome",
    "PermissionMode",
    "PluginDetail",
    "PreflightProblem",
    "ProviderRetried",
    "ProviderRetry",
    "Refusal",
    "ReplicateKey",
    "Requested",
    "RunLimits",
    "SessionId",
    "SettingSource",
    "Settings",
    "SubagentStarted",
    "SystemPromptMode",
    "TextDelta",
    "TimingBasis",
    "ToolEnded",
    "ToolNameMap",
    "ToolSpec",
    "ToolStarted",
    "Trajectory",
    "TurnEnded",
    "Usage",
    "UsageGranularity",
    "UsageTotal",
    "VersionRange",
    "WorkspaceBuild",
    "as_object",
    "at_epoch_ms",
    "base_url_problem",
    "builtin_rates",
    "command_detail",
    "counted_turn_end",
    "cut_head",
    "epoch_stamp",
    "finished",
    "fresh_input",
    "json_object",
    "kind_for_http_status",
    "needs_staged_reference",
    "permission_status",
    "price_turn",
    "probe_executable",
    "prune_tree",
    "refusal_status",
    "register_pricing",
    "renamed_args",
    "result",
    "run_agent_judge",
    "scored_zero",
    "sequenced",
    "sum_usage",
    "text_field",
    "text_then_tool_blocks",
    "to_bedrock_inference_profile",
    "token_count",
    "toml_string",
    "total_cost",
    "unrunnable",
    "usd_amount",
    "vendor_mount_point",
    "version_number",
]
