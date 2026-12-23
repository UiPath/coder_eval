"""A judge transcript as YAML a reviewer reads: block literals for the long fields.

Rendering and parsing only; `RunStore.write_judge_transcript` is what writes it.
"""

from __future__ import annotations

import yaml

from coder_eval.schema.records.grade import JudgeTranscript


class _BlockLiteralDumper(yaml.SafeDumper):
    """A dumper that writes a multi-line string as a ``|`` block, so a prompt stays readable."""


def _represent_text(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_BlockLiteralDumper.add_representer(str, _represent_text)


def transcript_yaml(transcript: JudgeTranscript) -> str:
    """The transcript's seven keys in 0.12.7's order, a multi-line value as a ``|`` block."""
    return yaml.dump(
        transcript.model_dump(mode="json"),
        Dumper=_BlockLiteralDumper,
        sort_keys=False,
        allow_unicode=True,
        width=100,
    )


class _AliaslessLoader(yaml.SafeLoader):
    """A safe loader that refuses an alias: an alias can expand a small file without bound."""

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("a judge transcript holds no YAML alias")
        return super().compose_node(parent, index)


def load_transcript_yaml(text: str) -> object:
    """The YAML document in ``text``. `transcript_yaml` writes no alias, so one is refused.

    Raises:
        yaml.YAMLError: the text does not parse, or holds an alias.
        RecursionError: the nesting is too deep for the parser.
    """
    loader = _AliaslessLoader(text)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()
