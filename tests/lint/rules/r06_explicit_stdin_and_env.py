"""R06: every spawn names its stdin, no host environment reaches a command, and an asyncio pipe has a line limit.

Three defects, each of which passes every type check and most tests.

*An inherited stdin.* A CLI that finds a terminal on fd 0 waits on it, and the run burns its
whole timeout. Under pytest fd 0 is a closed pipe, so the same code is green. Every
``subprocess`` or ``asyncio`` spawn passes ``stdin=`` explicitly, whatever value it chooses.

*An inherited environment.* Handing ``os.environ`` to a command puts the operator's credentials
and PATH inside a criterion or an agent, so a grade depends on who ran it. A ``run``, ``exec`` or
``exec_stream`` call, or a callee whose name ends in ``Launch``, may not pass ``environ`` as
``env=``.

*A short line limit.* asyncio reads a pipe line by line with a 64 KiB limit, and one longer line
(an agent's Write of a whole file) raises and ends the stream. An ``asyncio`` spawn whose
``stdout=`` or ``stderr=`` names ``PIPE`` passes ``limit=``. A ``PIPE`` passed through
``**kwargs`` is not seen.

A spawn is found by any spelling an import gives it: ``import subprocess as sp; sp.run(...)`` and
``from subprocess import run; run(...)`` are both ``subprocess.run``.

``# noqa: R06`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast

from tests.lint.rules.base import BaseRule, callee, imported_names, in_source, qualified, reads_environ


_ASYNCIO_SPAWNERS = frozenset({"create_subprocess_exec", "create_subprocess_shell"})
_SPAWNERS: dict[str, frozenset[str]] = {
    "subprocess": frozenset({"run", "Popen", "call", "check_call", "check_output"}),
    "asyncio": _ASYNCIO_SPAWNERS,
    "asyncio.subprocess": _ASYNCIO_SPAWNERS,
}
"""Every way this project can start a process, by who it is asked of. Requiring the receiver is
what keeps ``env.run`` out of check one — an `Environment` names its own stdin default, and the
protocol is where that is decided — and pairing each name with its own receiver is what keeps
``asyncio.run``, which starts an event loop and no process, out of it too."""

_ENV_TAKERS = frozenset({"run", "exec", "exec_stream"})
_LAUNCH_SUFFIX = "Launch"


class SpawnRule(BaseRule):
    """A rule that judges process spawns, however the module's imports spell the spawner."""

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        self._imported: dict[str, str] = {}

    def visit_Module(self, node: ast.Module) -> None:
        self._imported = imported_names(node)
        self.generic_visit(node)

    def spawner(self, node: ast.Call) -> tuple[str, str] | None:
        """``(receiver, name)`` from `_SPAWNERS` when the call starts a process, else ``None``."""
        dotted = qualified(node.func, self._imported)
        if dotted is None:
            return None
        module, _, name = dotted.rpartition(".")
        for receiver in (module, module.rpartition(".")[2]):
            if name in _SPAWNERS.get(receiver, ()):
                return receiver, name
        return None


class ExplicitStdinAndEnv(SpawnRule):
    id = "R06"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        self._in_scope = in_source(filepath)

    def visit_Call(self, node: ast.Call) -> None:
        if self._in_scope:
            self._judge_stdin(node)
            self._judge_env(node)
            self._judge_line_limit(node)
        self.generic_visit(node)

    def _judge_stdin(self, node: ast.Call) -> None:
        spawned = self.spawner(node)
        if spawned is None or any(keyword.arg == "stdin" for keyword in node.keywords):
            return
        name = spawned[1]
        self.violation(
            node,
            f"`{name}` inherits stdin. A CLI that finds a terminal on fd 0 waits on it and the "
            "run burns its timeout, while under pytest fd 0 is a closed pipe and the same code "
            "passes. Pass stdin= explicitly (arch#rule-policy-host-processes).",
            span="line",
        )

    def _judge_env(self, node: ast.Call) -> None:
        name = callee(node)
        if name is None or not (name in _ENV_TAKERS or name.endswith(_LAUNCH_SUFFIX)):
            return
        for keyword in node.keywords:
            if keyword.arg == "env" and reads_environ(keyword.value):
                self.violation(
                    node,
                    f"`{name}` is handed the host environment. A criterion or a harness takes an "
                    "explicit mapping, or the operator's credentials and PATH decide the grade "
                    "(arch#rule-policy-host-processes, arch#environment).",
                    span="line",
                )
                return

    def _judge_line_limit(self, node: ast.Call) -> None:
        spawned = self.spawner(node)
        if spawned is None or spawned[1] not in _ASYNCIO_SPAWNERS:
            return
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        if "limit" in keywords or not any(_names_pipe(keywords.get(name)) for name in ("stdout", "stderr")):
            return
        self.violation(
            node,
            f"`{spawned[1]}` reads a pipe with asyncio's 64 KiB line limit, and one longer line (an agent's "
            "Write of a whole file) raises and ends the stream. Pass limit=coder_eval_adapter.spawn.LINE_LIMIT_BYTES.",
            span="line",
        )


def _names_pipe(value: ast.expr | None) -> bool:
    return (isinstance(value, ast.Name) and value.id == "PIPE") or (
        isinstance(value, ast.Attribute) and value.attr == "PIPE"
    )
