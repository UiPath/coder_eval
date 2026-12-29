# 0002. The repository, its packages, the install and the release

## Context

The code ships as eleven Python distributions from one repository: the core package, eight built-in
harness packages (two in the base install, six behind extras) and two vendor packages behind
extras, beside a Claude Code plugin and a GitHub Action (arch#package-layout). Eleven distributions
that release together can drift: an install mixes versions, a version literal disagrees with the
others, or the install command differs between a developer, CI and the docs.

## Decision

- <a id="layers-point-down"></a>**The layers point down, and one document writes the chain.** The
  order is the `Layers point down` contract of `[tool.importlinter]` in `pyproject.toml`.
  `CLAUDE.md` is the one document that writes the chain; `tests/test_tree_hygiene.py` checks it
  against the contract and fails a second document that writes it.
- <a id="extra-optional-task-needs"></a>**An extra is optional, and a task that needs a missing one
  is a `plan` error.** Without `[uipath]`, a task that names `uipath_eval` is refused when it loads,
  and the message lists the extras: the model is in the extra's package
  (ADR 0032#criterion-union-is-open). Without a harness extra, `plan` refuses a task whose
  `agent.type` is behind it, and names the extra. `make verify-noextra` proves it.
- <a id="harness-extra-named-kind"></a>**The base install is the core, `none` and Claude Code; every
  other built-in harness is an extra named after its `agent.type`.** The extras are `[codex]`,
  `[antigravity]`, `[opencode]`, `[pi]`, `[grok-build]` and `[freehand]`. Delegate stays in
  `[uipath]` with the UiPath criteria. `[all]` installs every harness extra and `[uipath]`. Claude
  Code is in the base because it is the default kind (`experiments/default.yaml`). Codex and
  Antigravity bring large binaries that a Claude user never runs; the other four drive a CLI that
  the user installs separately, and follow the same rule, so that every harness outside the base
  installs the same way. `plan` reads the extras from the `coder-eval` distribution's metadata
  (`schema/inputs/agent_config.py::kind_extra`), so the core names no kind (R07).
- <a id="nine-distributions-pinned-both"></a>**The sibling distributions pin each other with `==`
  both ways.** The root depends on each base harness package, and each extra names its
  distributions, as `<distribution>==<version>`, and each harness and vendor package depends on
  `coder-eval==<version>`. So no install mixes a core and a harness of different versions.
- <a id="every-version-is-final"></a>**Every version is a final `X.Y.Z`, and `main` holds the next
  release's.** `tools/set_version.py::VERSION_PATTERN` admits nothing else, and `check` refuses a
  root version outside it. So a `vX.Y.Z` tag matches the committed files with no version commit, and
  every release moves `latest`.
- <a id="export-warns-off-index"></a>**The Harbor export warns when coder-eval did not come from a
  package index.** The exported Dockerfile installs `coder-eval[<extras>]==<version>` from PyPI,
  with the extras of the task's criteria and of its agent kind. So for any other install
  (`cli/export_command.py::_installed_from_index`) the export tells the user to build the wheels
  into the export.
- <a id="internal-packages-never-released"></a>**A workspace member that the release does not name
  is never released to PyPI.** `tools/set_version.py::manifests` names the released manifests: the
  root, each harness package and each vendor package. The release builds by name each distribution
  that it names (`tools/build_release.py`), and no generated page names a kind that no released
  distribution registers. UiPath's internal harnesses ship from the `UiPath/coder_eval_uipath`
  repository.
- <a id="uipath-name-is-vendor"></a>**`coder-eval-uipath` on PyPI is the `vendors/uipath`
  distribution.** The plugin of that name in `UiPath/coder_eval_uipath` is never published, and no
  environment holds it beside this one: it needs `coder-eval<0.13`.
- <a id="release-tag"></a>**A release is a tag.** `.github/workflows/release.yml` is the only path
  to PyPI. It runs on manual dispatch, and only on a `v*` tag. It builds each released distribution
  by name and publishes by trusted publishing: the harness and vendor distributions first, and the
  root last. While the root is absent, an unpinned install still resolves the last release. A root
  on the index without its siblings makes an unpinned install resolve an older release with no
  error. A write permission goes only to the job that needs it.

## Alternatives rejected

- **The layer chain written in each document that needs it.** Each copy drifts from the contract.
- **Unpinned sibling requirements.** An install could mix a core package and a harness package of
  different versions.
- **`pytest.importorskip("coder_eval_uipath")` in the vendor suite.** The gate then does not run
  code that ships, and the vendor package falls out of the coverage figure.
- **The warning keyed on a `.dev` or `+` version.** A source install of a final version then does
  not warn.
- **A `.devN` version on `main`, or rc pre-releases.** Each release then needs a version commit, and
  no consumer installs a pre-release.
- **Every built-in harness in the base install.** A venv with every harness is 838 MB, where 0.12.20
  is 425 MB. The compressed Codex (119 MB) and Antigravity (38 MB) wheels hold binaries that a user
  of one harness never runs.
- **Only Codex and Antigravity behind extras.** One harness installs differently from another, with
  no rule.
- **Claude Code behind an extra too.** The default kind would then fail on a bare install.
- **One upload of every distribution.** The upload order is the file order, and the root sorts
  first.
- **Renaming one of the two packages.** Both would install, and the shared `coder_eval_uipath`
  import folder would mix their files with no warning.

## Consequences

- A new extra that the gate needs goes into `SYNC_EXTRAS`, not into a workflow line.
- A built-in harness outside the base install gets an extra named after its kind and a place in
  `[all]`.
- A change to the layer order edits the contract and `CLAUDE.md` in the same change.
- After a release, a `make set-version` commit gives `main` the next release's version.
