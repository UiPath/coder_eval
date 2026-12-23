"""The fifteen success criteria a task may declare, and the union that discriminates them.

The concrete criteria are split across :mod:`.files`, :mod:`.trajectory` and :mod:`.judges` for
the module cap; :mod:`.base` holds what they share. Import from here: this package's surface is
the union and every name a task YAML can name.
"""

from typing import Annotated

from pydantic import Field

from coder_eval.schema.inputs.criteria.base import (
    JUDGE_SECURITY_IGNORE_FLOOR,
    BaseSuccessCriterion,
    LivePolarity,
    LiveSuccessCriterion,
    StopEarlyPolicy,
)
from coder_eval.schema.inputs.criteria.files import (
    ClassificationMatchCriterion,
    FileCheckCriterion,
    FileContainsCriterion,
    FileExistsCriterion,
    FileMatchesRegexCriterion,
    JMESPathAssertion,
    JsonCheckCriterion,
    RegexPattern,
)
from coder_eval.schema.inputs.criteria.judges import AgentJudgeCriterion, LLMJudgeCriterion
from coder_eval.schema.inputs.criteria.trajectory import (
    CliCalledCriterion,
    CommandExecutedCriterion,
    CommandMatchOn,
    CommandsEfficiencyCriterion,
    ReferenceComparisonCriterion,
    RunCommandCriterion,
    SkillTriggeredCriterion,
    UiPathEvalCriterion,
)


SuccessCriterion = Annotated[
    FileExistsCriterion
    | FileContainsCriterion
    | RunCommandCriterion
    | FileMatchesRegexCriterion
    | FileCheckCriterion
    | JsonCheckCriterion
    | ReferenceComparisonCriterion
    | CommandExecutedCriterion
    | CliCalledCriterion
    | CommandsEfficiencyCriterion
    | UiPathEvalCriterion
    | ClassificationMatchCriterion
    | SkillTriggeredCriterion
    | LLMJudgeCriterion
    | AgentJudgeCriterion,
    Field(discriminator="type"),
]
"""The ``type`` tag is required in YAML: a missing or unknown one raises one discriminator error
instead of smart-union coercion across fifteen variants."""

__all__ = [
    "JUDGE_SECURITY_IGNORE_FLOOR",
    "AgentJudgeCriterion",
    "BaseSuccessCriterion",
    "ClassificationMatchCriterion",
    "CliCalledCriterion",
    "CommandExecutedCriterion",
    "CommandMatchOn",
    "CommandsEfficiencyCriterion",
    "FileCheckCriterion",
    "FileContainsCriterion",
    "FileExistsCriterion",
    "FileMatchesRegexCriterion",
    "JMESPathAssertion",
    "JsonCheckCriterion",
    "LLMJudgeCriterion",
    "LivePolarity",
    "LiveSuccessCriterion",
    "ReferenceComparisonCriterion",
    "RegexPattern",
    "RunCommandCriterion",
    "SkillTriggeredCriterion",
    "StopEarlyPolicy",
    "SuccessCriterion",
    "UiPathEvalCriterion",
]
