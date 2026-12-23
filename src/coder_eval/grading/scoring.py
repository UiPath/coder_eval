"""The static-analysis scorers `reference_comparison` compares two files with.

AST and token sequence similarity over one `difflib` ratio. Every score is in [0.0, 1.0] and 1.0
is best.
"""

from __future__ import annotations

import ast
import tokenize
from dataclasses import dataclass
from difflib import SequenceMatcher
from io import BytesIO


EXACT_SIMILARITY_LIMIT = 5000
"""The longest sequence scored with every element counted; a longer one is scored with autojunk."""


@dataclass(frozen=True)
class SequenceRatio:
    """A similarity in [0.0, 1.0], and whether difflib's autojunk heuristic made it.

    `elements` is the length of the longer sequence.
    """

    value: float
    autojunk: bool
    elements: int


def sequence_ratio(agent: list[str], reference: list[str]) -> SequenceRatio:
    """`SequenceMatcher.ratio()` of the two sequences.

    Every element counts while both sequences are at most `EXACT_SIMILARITY_LIMIT` long. Past
    that, the exact match is too slow to run on one grade, so difflib's autojunk runs instead.
    """
    elements = max(len(agent), len(reference))
    autojunk = elements > EXACT_SIMILARITY_LIMIT
    value = SequenceMatcher(None, agent, reference, autojunk=autojunk).ratio()
    return SequenceRatio(value=value, autojunk=autojunk, elements=elements)


def score_ast_similarity(agent_code: str, reference_code: str) -> SequenceRatio:
    """Compare AST structures using node type sequences.

    Args:
        agent_code: Agent's implementation source code
        reference_code: Reference implementation source code

    Returns:
        Similarity [0.0, 1.0] of the node type sequences, with every node counted up to
        `EXACT_SIMILARITY_LIMIT` nodes and difflib's autojunk past it

    Raises:
        SyntaxError: If either code cannot be parsed
    """
    return sequence_ratio(_get_node_types(ast.parse(agent_code)), _get_node_types(ast.parse(reference_code)))


def _get_node_types(tree: ast.AST) -> list[str]:
    """Node type names in breadth-first order, as `ast.walk` visits (e.g. ['Module', 'FunctionDef'])."""
    return [type(node).__name__ for node in ast.walk(tree)]


def score_token_similarity(agent_code: str, reference_code: str) -> SequenceRatio:
    """Compare tokenized code sequences.

    Uses token types (not literal values) for flexibility. For example,
    different variable names or string literals won't affect the score.

    Args:
        agent_code: Agent's implementation source code
        reference_code: Reference implementation source code

    Returns:
        Similarity [0.0, 1.0] of the token type sequences, with every token counted up to
        `EXACT_SIMILARITY_LIMIT` tokens and difflib's autojunk past it
    """
    return sequence_ratio(_tokenize(agent_code), _tokenize(reference_code))


def _tokenize(code: str) -> list[str]:
    """Token type names of ``code`` (e.g. ['NAME', 'OP', 'NUMBER']); incomplete code gives what it has."""
    tokens = []
    try:
        readline = BytesIO(code.encode()).readline
        for tok in tokenize.tokenize(readline):
            tokens.append(tokenize.tok_name[tok.type])
    except tokenize.TokenError:
        pass
    return tokens
