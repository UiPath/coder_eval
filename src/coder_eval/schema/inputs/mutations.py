"""The ordered prompt transforms a variant applies to a task's base ``initial_prompt``."""

from __future__ import annotations

import re
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from coder_eval.schema.inputs.base import Input
from coder_eval.schema.inputs.regex import require_regex


class PromptPrefix(Input):
    """Prepend text to the prompt."""

    type: Literal["prefix"] = "prefix"
    content: str = Field(description="Text to prepend before the base prompt")
    separator: str = Field(default="\n\n", description="Separator between prefix and base prompt")


class PromptSuffix(Input):
    """Append text to the prompt."""

    type: Literal["suffix"] = "suffix"
    content: str = Field(description="Text to append after the base prompt")
    separator: str = Field(default="\n\n", description="Separator between base prompt and suffix")


class PromptReplace(Input):
    """Find and replace text in the prompt."""

    type: Literal["replace"] = "replace"
    pattern: str = Field(description="Text or regex pattern to find")
    replacement: str = Field(description="Replacement text")
    regex: bool = Field(default=False, description="Whether pattern is a regular expression")

    @model_validator(mode="after")
    def validate_regex_compiles(self) -> Self:
        """Refuse a regex ``pattern`` that does not compile, or a ``replacement`` it cannot expand."""
        if self.regex:
            require_regex(self.pattern, 0, "PromptReplace.pattern")
            try:
                re.compile(self.pattern).sub(self.replacement, "")
            except (re.error, IndexError) as exc:
                raise ValueError(f"PromptReplace.replacement is not a valid template for the pattern: {exc}") from exc
        return self


class PromptTemplate(Input):
    """Substitute template variables in the prompt using {variable_name} syntax."""

    type: Literal["template"] = "template"
    variables: dict[str, str] = Field(description="Mapping of variable names to values")


PromptMutation = Annotated[
    PromptPrefix | PromptSuffix | PromptReplace | PromptTemplate,
    Field(discriminator="type"),
]


def apply_prompt_mutations(
    base_prompt: str,
    mutations: list[PromptMutation],
) -> str:
    """Apply an ordered list of mutations to a base prompt, each over the previous result.

    Args:
        base_prompt: The original prompt text.
        mutations: Ordered list of mutation operations.

    Returns:
        The transformed prompt string.
    """
    result = base_prompt
    for m in mutations:
        match m:
            case PromptPrefix():
                result = m.content + m.separator + result
            case PromptSuffix():
                result = result + m.separator + m.content
            case PromptReplace():
                if m.regex:
                    result = re.sub(m.pattern, m.replacement, result)
                else:
                    result = result.replace(m.pattern, m.replacement)
            case PromptTemplate():
                for key, val in m.variables.items():
                    result = result.replace(f"{{{key}}}", val)
    return result
