"""R10: a ``Fact`` decoder is a pure function of the line it is given.

The defect is a replayed trajectory that differs from the recorded one. ``replay`` re-derives a
trajectory from the stored bytes of ``stream.jsonl``, and the gates compare it against the live
run. A decoder that reads a clock, the filesystem, the environment or a random number, or spawns
anything, gives a different answer on the second pass.

Inside any ``def decode``, ``def decode_event``, ``def decode_followed`` or ``def flush`` (a
`JsonLineDecoder`'s three hooks) under ``src/coder_eval/``, ``harnesses/`` or ``vendors/`` the rule
flags a call to a clock, file, process, ``getenv`` or random function, an ``os.environ`` read and
any ``await``. An ``async def`` of any of them is a violation. A module that defines one may not import
``coder_eval.kernel.pricing``.

``# noqa: R10`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast

from tests.lint.rules.base import BaseRule, callee, in_source
from tests.lint.violation import Violation


_DECODERS = frozenset({"decode", "decode_event", "decode_followed", "flush"})
_PRICING = "coder_eval.kernel.pricing"

_IMPURE_CALLS = frozenset(
    {
        "now",
        "utcnow",
        "today",
        "monotonic",
        "perf_counter",
        "time",
        "open",
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "run",
        "Popen",
        "create_subprocess_exec",
        "create_subprocess_shell",
        "getenv",
        "random",
        "uniform",
    }
)
"""Everything that makes a second pass answer differently: a clock, I/O, a process, a draw."""


class DecoderIsPure(BaseRule):
    id = "R10"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        self._in_scope = in_source(filepath)
        self._defines_decoder = False

    def check(self, tree: ast.AST) -> list[Violation]:
        """Find the decoders first: a module-level import is judged by what the module defines."""
        self._defines_decoder = any(
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in _DECODERS
            for node in ast.walk(tree)
        )
        return super().check(tree)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if self._in_scope and node.name in _DECODERS:
            self._judge_body(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if self._in_scope and node.name in _DECODERS:
            self.violation(
                node,
                f"`async def {node.name}` can await, and a decoder that can await can do I/O. "
                "A decoder is a pure function of its line; the kernel owns every wait.",
                span="line",
            )
            self._judge_body(node)
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        if self._in_scope and self._defines_decoder:
            for alias in node.names:
                if alias.name == _PRICING:
                    self._name_pricing(node)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if self._in_scope and self._defines_decoder and node.module == _PRICING:
            self._name_pricing(node)
        self.generic_visit(node)

    def _judge_body(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for inner in ast.walk(node):
            if isinstance(inner, ast.Await):
                self._name(inner, "a decoder awaits, so it waits on something outside its line")
            elif isinstance(inner, ast.Call) and (name := callee(inner)) in _IMPURE_CALLS:
                self._name(inner, f"a decoder calls `{name}`, which is a clock, an I/O or a draw")
            elif isinstance(inner, ast.Attribute) and inner.attr == "environ":
                self._name(inner, "a decoder reads the environment, which a replay cannot reproduce")

    def _name(self, node: ast.AST, what: str) -> None:
        self.violation(
            node,
            f"{what}. A trajectory is a pure function of the stored bytes (arch#rule-harness-decoder), so a "
            "replay of `stream.jsonl` must reproduce it exactly.",
            span="line",
        )

    def _name_pricing(self, node: ast.AST) -> None:
        self.violation(
            node,
            "a decoding module imports coder_eval.kernel.pricing. Pricing a turn is the kernel's "
            "decision, made once in price_turn; a decoder that prices records the cost twice "
            "under two rules.",
            span="line",
        )
