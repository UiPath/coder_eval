"""The legacy boundary: 0.12.7's ``task.json`` and ``run.json`` shapes, read and written.

`migrate` converts a 0.12.7 run (`run`, `reader`, `detail`, `execution`, `steps`); the Evalboard
bridge writes the old keys and files (`bridge`, `rollups`, and `compat`'s ``task_json_view``). Only
`reports.publish` and `cli.migrate_command` import this package (an import-linter contract). Import
from the owning submodule; this package is not a facade.
"""
