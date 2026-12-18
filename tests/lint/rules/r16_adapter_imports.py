"""R16: no coder-eval code runs in the agent's environment.

The defect is a coder-eval module imported by the code that runs in the agent's environment as
the agent's uid: `coder_eval_adapter` and each plugin's ``adapter.py``. coder-eval code there lowers
the grading boundary. In ``src/coder_eval_adapter`` every import's root is in
`sys.stdlib_module_names` or is ``coder_eval_adapter``. In an ``adapter.py`` directly inside a
harness or vendor package, no import's root starts with ``coder_eval`` except
``coder_eval_adapter``, and no import is relative, because a relative import names the plugin's
own package.

``# noqa: R16`` on the offending line suppresses it, and R11 makes it name a reason and an ADR.
"""

import ast
import re
import sys

from tests.lint.rules.base import EXTENSION_TREES, BaseRule


ADAPTER_PACKAGE = "coder_eval_adapter"
_IN_THE_PACKAGE = re.compile(rf"(?:^|/)src/{ADAPTER_PACKAGE}/")
_A_PLUGIN_ADAPTER = re.compile(rf"(?:^|/)(?:{'|'.join(EXTENSION_TREES)})/[^/]+/coder_eval_[^/]+/adapter\.py$")


class AdapterImports(BaseRule):
    id = "R16"

    def __init__(self, filepath: str) -> None:
        super().__init__(filepath)
        normalized = filepath.replace("\\", "/")
        self._package = bool(_IN_THE_PACKAGE.search(normalized))
        self._plugin_adapter = bool(_A_PLUGIN_ADAPTER.search(normalized))

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self._judge(node, alias.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level:
            if self._plugin_adapter:
                self.violation(node, "a relative import in an adapter.py names the plugin's own package", span="line")
        else:
            self._judge(node, node.module or "")
        self.generic_visit(node)

    def _judge(self, node: ast.stmt, module: str) -> None:
        root = module.split(".")[0]
        if self._package and root != ADAPTER_PACKAGE and root not in sys.stdlib_module_names:
            self.violation(node, f"{ADAPTER_PACKAGE} imports the standard library only, not {module}", span="line")
        elif self._plugin_adapter and root.startswith("coder_eval") and root != ADAPTER_PACKAGE:
            self.violation(
                node, f"an adapter.py imports no coder-eval code but {ADAPTER_PACKAGE}: {module}", span="line"
            )
