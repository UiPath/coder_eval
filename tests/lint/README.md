# The lint ladder

Each rule is enforced by a `lint`-marked test (`make lint`); a rule once on stays on unless an ADR deletes it under the one condition of [ADR 0020#rule-once-stays-unless](../../docs/adr/0020-tests-ci-and-the-dev-loop.md#rule-once-stays-unless).

| Id | Rule |
|---|---|
| ruff | the selection and the limits in `[tool.ruff.lint]` of `pyproject.toml` ([arch#values-lint](../../docs/design/architecture.md#values-lint)); `TID251` (banned-api) holds the tests of each harness to `coder_eval.spi` and `coder_eval.testing` (ADR 0020#one-contract-holds-eight) |
| pyright | strict over `src/coder_eval`, `src/coder_eval_adapter`, `harnesses`, `vendors`, `tools` and `tests/live`, with the `reportUnknown*` family off, for Linux and for Windows; no other test directory and not `spikes/` (ADR 0020#documents-name-pyright-scope). pyright sees a `sys.platform` check as a guard, but not `hasattr` or the `POSIX` constant, which a test stubs to run the other arm; so a name that `POSIX` guards carries `# pyright: ignore[reportAttributeAccessIssue]` with its reason |
| size | the module / class / function budget test |
| `import-linter` | the layers of the `Layers point down` contract in `pyproject.toml`; no core module imports `coder_eval.testing` or `coder_eval.spi` (a `forbidden` contract); `schema` imports nothing from the package; only `reports.publish`, `cli.migrate_command`, `tests` and `tools` import `pipeline.legacy`; tools do not import tests; no layer below `cli` imports `typer` or `rich`; a plugin imports only the SPI; a vendor SDK is imported only in its plugin's `adapter.py`, and only a test imports an `adapter` module (`tests/test_tree_hygiene.py`) (ADR 0020#tool-holds-rule-can, ADR 0020#one-contract-holds-eight and ADR 0020#vendor-sdk-imported-only) |
| R01 | every YAML-facing model is `extra="forbid"`; every record model is `frozen=True`. Input models derive from `Input`, which holds `extra="forbid"` and the removed keys (ADR 0015#removed-key-refused-fix) |
| R02 | run-directory filenames and atomic writes exist only in the store (`pipeline/run_store.py`, `pipeline/run_layout.py`), and no `*.log` name outside it |
| R03 | `Score` is matched exhaustively; no `score or 0`, no `float | None` for a measurement |
| R04 | an unmeasured duration or token count is `None`, never `0` or `0.0` as a default |
| R05 | no timing literal or subtraction in `src/coder_eval` outside `kernel/timing.py` and `schema/records/common.py` |
| R06 | every subprocess spawn passes `stdin=`; no `os.environ` reaches `Workspace.run` or a `Launch.env`; an asyncio spawn that pipes stdout or stderr passes `limit=` |
| R07 | no harness kind name in `src/coder_eval` except an agentless kind; the registry is the only list |
| R08 | every live criterion ships `ContractCase`s |
| R09 | generated surfaces (JSON Schema, record docs, parity tables, criteria reference, pricing table) match `make generate` |
| R10 | a `Fact` decoder is pure: no clock, no I/O, no pricing import in `decode`, `decode_event`, `decode_followed` or `flush` |
| R11 | no `# noqa` for `R*` without a reason and an ADR, `architecture.md#<slug>` or `DECISIONS.md#<slug>` link |
| R12 | a function body (the docstring dropped, 3 or more statements) occurs once in the shipped packages; a tree rule |
| R13 | no three-argument `getattr` whose name is not a string literal |
| R14 | a set of two or more string `Literal` members is spelled once in the shipped packages; a tree rule |
| R15 | no `chmod` that ORs in a group or other bit in shipped code |
| R16 | `coder_eval_adapter` imports the standard library only, and a plugin's `adapter.py` imports no coder-eval code but `coder_eval_adapter` and no relative module |
| R17 | a `subprocess` call in text mode names `encoding=` |
| R18 | a pattern that ends in an unescaped `$` is not applied with `match` or `search`: `fullmatch` for the whole string, `\Z` for a suffix |
| R19 | in `tests/` and each plugin's tests, a spawn whose `env=` is a fresh mapping passes it through `windows_environ` on the Windows arm, unless the test skips on Windows or carries a mark that `make test` deselects |
