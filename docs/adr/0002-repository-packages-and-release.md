# 0002. The repository, its packages, the install and the release

## Context

The code ships as ten Python distributions from one repository: the core package, seven built-in
harness packages (two in the base install, five behind extras) and two vendor packages behind
extras, beside a Claude Code plugin and a GitHub Action (arch#package-layout). Ten distributions
that release together can drift: an install mixes versions, a version literal disagrees with the
others, or the install command differs between a developer, CI and the docs.

## Decision

- <a id="layers-point-down"></a>**The layers point down, and one document writes the chain.** The
  order is the `Layers point down` contract of `[tool.importlinter]` in `pyproject.toml`.
  `CLAUDE.md` is the one document that writes the chain; `tests/test_tree_hygiene.py` checks it
  against the contract and fails a second document that writes it.
- <a id="extra-optional-task-needs"></a>**An extra is optional, and a task that needs a missing one
  is a `plan` error.** Without `[uipath]`, `plan` refuses a task that names `uipath_eval` and names
  the extra. Without a harness extra, `plan` refuses a task whose `agent.type` is behind it, and
  names the extra. The core schema holds the `UiPathEvalCriterion` model, so a task validates
  without the extra. `make verify-noextra` proves it in one venv, synced three times, each time
  without `--all-packages`: synced base-only, it refuses each opt-in kind; synced with exactly
  `[all]`, it registers every built-in kind; synced with `[all]` but without `coder-eval-uipath`,
  it refuses `uipath_eval`.
- <a id="harness-extra-named-kind"></a>**The base install is the core, `none` and Claude Code; every
  other built-in harness is an extra named after its `agent.type`.** The extras are `[codex]`,
  `[antigravity]`, `[opencode]`, `[pi]` and `[grok-build]`. Delegate stays in `[uipath]` with the
  UiPath criteria. `[all]` installs every harness extra and `[uipath]`. Claude Code is in the base
  because it is the default kind (`experiments/default.yaml`). Codex and Antigravity bring large
  binaries that a Claude user never runs: the Codex binary wheel is 119 MB and the Antigravity wheel
  is 38 MB, compressed, and a venv with every harness is 838 MB, where 0.12.20 is 425 MB. OpenCode,
  Pi and Grok Build drive a CLI that the user installs separately. They follow the same rule, so
  that every harness outside the base installs the same way. `plan` reads the extras from the `coder-eval`
  distribution's metadata (`schema/inputs/agent_config.py::kind_extra`), so the core names no kind
  (R07). Every command that reads the records of a run (`report`, `evaluate`, `aggregate`, a resumed
  `run` or `execute`, the Harbor reward) also needs the extra of the run's kind, and its error names
  the extra. `migrate` quarantines a 0.12 replicate of such a kind and logs the extra, so install
  the extra and migrate again.
- <a id="nine-distributions-pinned-both"></a>**The sibling distributions pin each other with `==`
  both ways.** The root depends on each base harness package, and each extra names its
  distributions, as `<distribution>==<version>`, and each harness and vendor package depends on
  `coder-eval==<version>`. So no install mixes a core and a harness of different versions.
- <a id="one-version-one-setter"></a>**One version for every package, with one setter and one
  check.** `tools/set_version.py::versioned_files` names every file that holds it; `make set-version
  V=<version>` rewrites each literal and every sibling `==` pin.
  `tests/test_action_version_pin.py::test_every_versioned_file_agrees` runs `check` on every commit.
- <a id="every-version-is-final"></a>**Every version is a final `X.Y.Z`, and `main` holds the
  next release's.** `tools/set_version.py::VERSION_PATTERN` admits no `.devN`, `aN`, `bN`,
  `rcN` or leading zero, and `check` refuses a root version outside it. So a `vX.Y.Z` tag
  matches the committed files with no version commit, and every release moves `latest`.
- <a id="export-warns-off-index"></a>**The Harbor export warns when coder-eval did not come from
  a package index.** The exported Dockerfile installs `coder-eval[<extras>]==<version>` from
  PyPI, with the extras of the task's criteria and of its agent kind. PEP 610
  writes `direct_url.json` for each direct-URL install (editable, path, wheel file, VCS), so
  `cli/export_command.py::_installed_from_index` reads it, and the export then tells the user to
  build the wheels into the export.
- <a id="internal-packages-never-released"></a>**A workspace member that the release does not name
  is never released to PyPI.** `tools/set_version.py::manifests` names the released manifests: the
  root, each harness package and each vendor package. The release builds by name each distribution
  that it names (`tools/build_release.py`), and the root sdist excludes each workspace tree that
  holds no released manifest. `tools/workspace.py::released_kinds` leaves out each kind that no
  released distribution registers, so no generated page names it. UiPath's internal harnesses ship
  from the `UiPath/coder_eval_uipath` repository.
- <a id="uipath-name-is-vendor"></a>**`coder-eval-uipath` on PyPI is the `vendors/uipath`
  distribution.** The plugin of that name in `UiPath/coder_eval_uipath` is never published, and no
  environment holds it beside this one: it needs `coder-eval<0.13`.
- <a id="release-tag"></a>**A release is a tag.** `.github/workflows/release.yml` runs on manual
  dispatch, and only on a `v*` tag. It checks every versioned file against the tag, builds each
  released distribution once, by name, and runs `make verify`. It publishes to PyPI by trusted
  publishing: the harness and vendor distributions first, and the root last. Then it installs the
  tag from PyPI in fresh environments and checks `coder-eval --version`. It pushes the two images
  to GHCR through `.github/workflows/images.yml`. While the root is absent, an unpinned install
  still resolves the last release. A root on the index without its siblings makes an unpinned
  install resolve an older release with no error. A write permission goes only to the job that
  needs it.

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
- **Every built-in harness in the base install.** 838 MB where 0.12.20 is 425 MB, for the Codex and
  Antigravity binaries that a user of one harness never runs.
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
- `release.yml` is the only path to PyPI, and it pushes the images to GHCR through `images.yml`.
- After a release, a `make set-version` commit gives `main` the next release's version.
