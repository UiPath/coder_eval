"""The fourteen built-in success criteria, and the open union that a plugin adds its own type to.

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
from coder_eval.schema.inputs.criteria.plugins import OpenCriterion
from coder_eval.schema.inputs.criteria.trajectory import (
    CliCalledCriterion,
    CommandExecutedCriterion,
    CommandMatchOn,
    CommandsEfficiencyCriterion,
    ReferenceComparisonCriterion,
    RunCommandCriterion,
    SkillTriggeredCriterion,
)


BuiltinCriterion = Annotated[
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
    | ClassificationMatchCriterion
    | SkillTriggeredCriterion
    | LLMJudgeCriterion
    | AgentJudgeCriterion,
    Field(discriminator="type"),
]
"""The built-in types. The ``type`` tag is required in YAML."""

SuccessCriterion = Annotated[BuiltinCriterion | BaseSuccessCriterion, OpenCriterion()]
"""A built-in criterion, or an installed plugin's: `OpenCriterion` chooses the model by ``type``."""

__all__ = [
    "JUDGE_SECURITY_IGNORE_FLOOR",
    "AgentJudgeCriterion",
    "BaseSuccessCriterion",
    "BuiltinCriterion",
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
]
