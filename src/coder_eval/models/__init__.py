"""Unified exports for all coder_eval data models.

All models can be imported from coder_eval.models regardless of
which submodule they're defined in.
"""

# Agent config
from coder_eval.models.agent_config import (
    GROK_ENDPOINTS_ENV,
    GROK_KEY_ENDPOINTS,
    GROK_XAI_HOST,
    AgentConfig,
    AntigravityAgentConfig,
    BaseAgentConfig,
    ClaudeCodeAgentConfig,
    CodexAgentConfig,
    DelegateAgentConfig,
    GrokApiBackend,
    GrokBuildAgentConfig,
    GrokEndpoint,
    GrokListedKey,
    GrokReasoningSummary,
    LocalPluginConfig,
    NoneAgentConfig,
    OpenCodeAgentConfig,
    PiAgentConfig,
    ResolvedAgentConfig,
    SystemPromptMode,
    SystemPromptSemantics,
    parse_agent_config,
    parse_grok_endpoints,
)

# Argv matching (shared by cli_called and record_cli response rules)
from coder_eval.models.cli_match import (
    CliMatch,
    FlagMatch,
)

# Host→container contract (staged as context.json under driver: docker)
from coder_eval.models.container_context import ContainerContext

# Container paths (leaf constants; re-exported so consumers obey CE001)
from coder_eval.models.container_paths import (
    CONTAINER_GRADE_WORKSPACE,
    CONTAINER_INPUT_DIR,
    CONTAINER_OUTPUT_DIR,
    CONTAINER_PLUGINS_DIR,
    CONTAINER_REFERENCE_DIR,
    CONTAINER_TASK_DIR,
    CONTAINER_WORK_DIR,
    IN_CONTAINER_ENV,
    REFERENCE_DIR_TOKEN,
    RESERVED_CONTAINER_DIRS,
    TASK_DIR_TOKEN,
    command_uses_token,
    path_uses_token,
)

# Enums
# Criteria
from coder_eval.models.criteria import (
    AgentJudgeCriterion,
    BaseSuccessCriterion,
    ClassificationMatchCriterion,
    CliCalledCriterion,
    CommandExecutedCriterion,
    CommandsEfficiencyCriterion,
    FileCheckCriterion,
    FileContainsCriterion,
    FileExistsCriterion,
    FileMatchesRegexCriterion,
    JMESPathAssertion,
    JsonCheckCriterion,
    LivePolarity,
    LiveSuccessCriterion,
    LLMJudgeCriterion,
    ReferenceComparisonCriterion,
    RegexPattern,
    RunCommandCriterion,
    SkillTriggeredCriterion,
    StopEarlyPolicy,
    SuccessCriterion,
    SystemOneJudgeCriterion,
    UiPathEvalCriterion,
)
from coder_eval.models.enums import (
    AgentKind,
    AgentState,
    ApiBackend,
    FinalStatus,
    PermissionMode,
    PreservationMode,
)

# Experiment
from coder_eval.models.experiment import (
    ExperimentDefaults,
    ExperimentDefinition,
    ExperimentResult,
    ExperimentVariant,
    ResolvedTask,
    TaskExperimentSummary,
    TaskResult,
    VariantAggregate,
    VariantResult,
)

# Judge
from coder_eval.models.judge import JudgeVerdict

# Judge defaults
from coder_eval.models.judge_defaults import (
    DEFAULT_JUDGE_MODEL,
    DEFAULT_SYSTEM_ONE_API_KEY_ENV,
    DEFAULT_SYSTEM_ONE_BASE_URL,
    DEFAULT_SYSTEM_ONE_MODEL,
)

# Limits
from coder_eval.models.limits import DEFAULT_STOP_EARLY_GATE_THRESHOLD, RunLimits

# Merge strategy
from coder_eval.models.merge_strategy import (
    APPEND_ORDER_KEY,
    MERGE_STRATEGY_KEY,
    AppendOrder,
    MergeField,
    MergeStrategy,
    append_order_of,
    classify_annotation,
    merge_strategy_of,
)

# Mutations
from coder_eval.models.mutations import (
    PromptMutation,
    PromptPrefix,
    PromptReplace,
    PromptSuffix,
    PromptTemplate,
    apply_prompt_mutations,
)

# Results
from coder_eval.models.results import (
    ClassificationCriterionResult,
    ClassLabelStats,
    ConfigLineageEntry,
    ConfusionEntry,
    CriterionAggregate,
    CriterionResult,
    CriterionResultUnion,
    CriterionStats,
    EarlyStopInfo,
    EarlyStopReason,
    EvaluationResult,
    FailedRowSummary,
    GradingErrorInfo,
    JudgeCriterionResult,
    JudgeTranscript,
    JudgeTranscriptToolCall,
    PostRunResult,
    ResultSummary,
    RunSummary,
    SimulationTelemetry,
    SkippedTask,
    SuiteRollup,
    TaskConfigRecord,
    ThresholdCheck,
    TurnRecord,
    eval_overhead_cost,
    eval_result_total_cost,
    judge_cost_usd,
    nothing_was_measured,
    row_cost_incomplete,
    simulator_cost_usd,
    sum_costs,
)

# Routing
from coder_eval.models.routing import (
    ROUTE_NAMES,
    ApiRoute,
    BedrockRoute,
    DirectRoute,
    JudgeTransport,
    LiteLLMRoute,
    resolve_evaluation_route,
    resolve_route,
    to_bedrock_inference_profile,
)

# Sandbox
from coder_eval.models.sandbox import (
    DEFAULT_ENV_PASSTHROUGH,
    LOOPBACK_HOSTS,
    RECORD_CLI_DIR,
    RECORD_CLI_LOG,
    RECORD_CLI_LOG_NAME,
    SIDECAR_MODULES,
    CliResponse,
    DockerBuildConfig,
    DockerDriverConfig,
    FlooDriverConfig,
    NodeEnvConfig,
    PythonEnvConfig,
    RecordedCli,
    ResourceLimits,
    SandboxConfig,
    normalize_egress_target,
    url_egress_target,
    validate_template_sources_list,
)
from coder_eval.models.system_one import (
    ChoiceQuestion,
    NoulQuestion,
    ScoreQuestion,
    SystemOneQuestion,
)

# Tasks
from coder_eval.models.tasks import (
    DEFAULT_SIMULATION_STOP_TOKEN,
    DEFAULT_SIMULATOR_MODEL,
    NORMALIZED_CRITERION_ALIASES,
    REMOVED_CRITERION_TYPES,
    ApiRouteContext,
    CheckerContext,
    CriteriaCheckTiming,
    Dataset,
    PostRunCommand,
    PreRunCommand,
    ReferenceSource,
    SimulationConfig,
    TaskDefinition,
)

# Telemetry
from coder_eval.models.telemetry import (
    AssistantMessage,
    CommandStatistics,
    CommandTelemetry,
    ContentBlock,
    ProviderCallCost,
    ProviderError,
    ReconciliationMessage,
    SlowestCommandInfo,
    TokenUsage,
    TranscriptMessage,
    UserMessage,
)

# Templates
from coder_eval.models.templates import (
    BaseTemplateSource,
    RepoSource,
    StarterFile,
    StarterFilesSource,
    TemplateDirSource,
    TemplateSource,
)


__all__ = [  # noqa: RUF022 - Keep grouped by category for readability
    # Agent config
    "AgentConfig",
    "AntigravityAgentConfig",
    "BaseAgentConfig",
    "ClaudeCodeAgentConfig",
    "CodexAgentConfig",
    "DelegateAgentConfig",
    "GROK_ENDPOINTS_ENV",
    "GROK_KEY_ENDPOINTS",
    "GROK_XAI_HOST",
    "GrokApiBackend",
    "GrokBuildAgentConfig",
    "GrokEndpoint",
    "GrokListedKey",
    "GrokReasoningSummary",
    "LocalPluginConfig",
    "NoneAgentConfig",
    "OpenCodeAgentConfig",
    "PiAgentConfig",
    "ResolvedAgentConfig",
    "SystemPromptMode",
    "SystemPromptSemantics",
    "parse_agent_config",
    "parse_grok_endpoints",
    # Enums
    "AgentKind",
    "AgentState",
    "ApiBackend",
    "FinalStatus",
    "PermissionMode",
    "PreservationMode",
    # Criteria
    "BaseSuccessCriterion",
    "ClassificationMatchCriterion",
    "FileExistsCriterion",
    "FileContainsCriterion",
    "FileCheckCriterion",
    "JMESPathAssertion",
    "JsonCheckCriterion",
    "RegexPattern",
    "RunCommandCriterion",
    "FileMatchesRegexCriterion",
    "ReferenceComparisonCriterion",
    "CommandExecutedCriterion",
    "CliCalledCriterion",
    "CliMatch",
    "CliResponse",
    "FlagMatch",
    "CommandsEfficiencyCriterion",
    "UiPathEvalCriterion",
    "LLMJudgeCriterion",
    "AgentJudgeCriterion",
    "SystemOneJudgeCriterion",
    "NoulQuestion",
    "ChoiceQuestion",
    "ScoreQuestion",
    "SystemOneQuestion",
    "SkillTriggeredCriterion",
    "StopEarlyPolicy",
    "LiveSuccessCriterion",
    "LivePolarity",
    "SuccessCriterion",
    # Routing
    "ROUTE_NAMES",
    "ApiRoute",
    "DirectRoute",
    "BedrockRoute",
    "LiteLLMRoute",
    "JudgeTransport",
    "resolve_route",
    "resolve_evaluation_route",
    "to_bedrock_inference_profile",
    # Templates
    "BaseTemplateSource",
    "RepoSource",
    "TemplateDirSource",
    "StarterFilesSource",
    "StarterFile",
    "TemplateSource",
    # Sandbox
    "DockerBuildConfig",
    "ContainerContext",
    "CONTAINER_INPUT_DIR",
    "CONTAINER_OUTPUT_DIR",
    "CONTAINER_GRADE_WORKSPACE",
    "CONTAINER_PLUGINS_DIR",
    "CONTAINER_REFERENCE_DIR",
    "IN_CONTAINER_ENV",
    "CONTAINER_TASK_DIR",
    "REFERENCE_DIR_TOKEN",
    "TASK_DIR_TOKEN",
    "command_uses_token",
    "path_uses_token",
    "CONTAINER_WORK_DIR",
    "RESERVED_CONTAINER_DIRS",
    "DEFAULT_ENV_PASSTHROUGH",
    "DockerDriverConfig",
    "FlooDriverConfig",
    "NodeEnvConfig",
    "PythonEnvConfig",
    "SandboxConfig",
    "RecordedCli",
    "RECORD_CLI_DIR",
    "RECORD_CLI_LOG",
    "RECORD_CLI_LOG_NAME",
    "SIDECAR_MODULES",
    "ResourceLimits",
    "LOOPBACK_HOSTS",
    "normalize_egress_target",
    "url_egress_target",
    "validate_template_sources_list",
    # Telemetry
    "AssistantMessage",
    "CommandTelemetry",
    "CommandStatistics",
    "ContentBlock",
    "ProviderCallCost",
    "ProviderError",
    "ReconciliationMessage",
    "SlowestCommandInfo",
    "TokenUsage",
    "TranscriptMessage",
    "UserMessage",
    # Results
    "ClassificationCriterionResult",
    "ClassLabelStats",
    "ConfigLineageEntry",
    "ConfusionEntry",
    "CriterionAggregate",
    "CriterionResult",
    "CriterionResultUnion",
    "CriterionStats",
    "FailedRowSummary",
    "ThresholdCheck",
    "JudgeCriterionResult",
    "JudgeTranscript",
    "JudgeTranscriptToolCall",
    "PostRunResult",
    "ResultSummary",
    "TurnRecord",
    "EarlyStopInfo",
    "EarlyStopReason",
    "EvaluationResult",
    "GradingErrorInfo",
    "SimulationTelemetry",
    "SuiteRollup",
    "TaskConfigRecord",
    "RunSummary",
    "SkippedTask",
    # Cost helpers, shared by RunSummary's computed fields and the reports so
    # every surface agrees on what a total costs and which rows lost money.
    "nothing_was_measured",
    "row_cost_incomplete",
    "eval_overhead_cost",
    "sum_costs",
    "eval_result_total_cost",
    "judge_cost_usd",
    "simulator_cost_usd",
    # Judge defaults
    "DEFAULT_JUDGE_MODEL",
    "DEFAULT_SYSTEM_ONE_MODEL",
    "DEFAULT_SYSTEM_ONE_BASE_URL",
    "DEFAULT_SYSTEM_ONE_API_KEY_ENV",
    "DEFAULT_STOP_EARLY_GATE_THRESHOLD",
    # Judge
    "JudgeVerdict",
    # Limits
    "RunLimits",
    # Merge strategy
    "MERGE_STRATEGY_KEY",
    "APPEND_ORDER_KEY",
    "AppendOrder",
    "MergeField",
    "MergeStrategy",
    "append_order_of",
    "classify_annotation",
    "merge_strategy_of",
    # Tasks
    "TaskDefinition",
    "ApiRouteContext",
    "CheckerContext",
    "DEFAULT_SIMULATION_STOP_TOKEN",
    "DEFAULT_SIMULATOR_MODEL",
    "NORMALIZED_CRITERION_ALIASES",
    "REMOVED_CRITERION_TYPES",
    "CriteriaCheckTiming",
    "Dataset",
    "PostRunCommand",
    "PreRunCommand",
    "ReferenceSource",
    "SimulationConfig",
    # Mutations
    "PromptPrefix",
    "PromptSuffix",
    "PromptReplace",
    "PromptTemplate",
    "PromptMutation",
    "apply_prompt_mutations",
    # Experiment
    "ExperimentDefaults",
    "ExperimentDefinition",
    "ExperimentResult",
    "ExperimentVariant",
    "ResolvedTask",
    "TaskExperimentSummary",
    "TaskResult",
    "VariantAggregate",
    "VariantResult",
]

# Typed as the discriminated union so an ``isinstance`` over the result list gets
# precise variant membership. The runtime objects are concrete subclasses either
# way; this mirrors the ``EvaluationResult.success_criteria_results`` field type.
type CriteriaResults = list[CriterionResultUnion]
type SuccessCriteria = list[SuccessCriterion]
type TurnRecords = list[TurnRecord]
