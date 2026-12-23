# Contributing to coder_eval

This file tells you how to set up the project, which checks a change must pass, and how to
send a change.

When you take part in this project, you agree to obey the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Reporting Security Issues

Do **not** open a public issue for a security vulnerability. Use the private process in
[SECURITY.md](SECURITY.md).

## Getting Started

You must have:

- **Python 3.13** or later.
- **[uv](https://docs.astral.sh/uv/)**. It manages the dependencies.

```bash
git clone https://github.com/UiPath/coder_eval.git
cd coder_eval
make sync
uv run pre-commit install
```

`make sync` installs the project with every extra that the gate needs. See the
[README](README.md) for the other installation options. `uv run pre-commit install` installs
the hooks, and the `commit-msg` hook checks each commit subject.

## Development Workflow

The `Makefile` holds all the checks. Run `make verify` before you push. It is the
local equivalent of CI.

| Command          | What it does                                                   |
|------------------|----------------------------------------------------------------|
| `make format`    | Formats the code with `ruff format`.                           |
| `make check`     | Checks the format, and runs `ruff check` and the layer contract. |
| `make typecheck` | Runs `pyright`.                                                |
| `make lint`      | Runs every lint-marked test: the lint ladder and the size budget. |
| `make quick`     | Runs `check`, `lint`, and the unit tests of the paths that your uncommitted change touches. |
| `make test`      | Runs the unit tests on `PYTEST_WORKERS` workers (default 4). It does not run live, docker or lint tests. |
| `make verify`    | Runs all the checks above, and the coverage gate.              |
| `make audit`     | Runs `pip-audit` and `bandit`. It needs the network, and `make verify` does not run it; CI runs both. |

The coverage gate is **80%** branch coverage.

## Coding Guidelines

- Read [CLAUDE.md](CLAUDE.md). It gives the layers, the rules and the build commands.
- Read [docs/design/architecture.md](docs/design/architecture.md). It gives the architecture.
- Write an ADR in [docs/adr/](docs/adr/) only for a decision with real alternatives, and edit it in
  place (ADR 0001#adr-written-only-decision and ADR 0001#adr-states-decision-holds). Write the ADR before you write the code.
- The lint ladder (the `R` rules, listed in `tests/lint/README.md`) enforces the rules. Once a rule
  is on, it stays on, unless an ADR deletes it under ADR 0020#rule-once-stays-unless.
- Import a model from the submodule that owns it.
- Keep each change small. Do not leave dead code or unused imports. All tests must pass.

## Commit Messages

Use **[Conventional Commits](https://www.conventionalcommits.org/)**:

```
<type>(<optional scope>): <description>

feat(env): add a retry to the clone step
fix(cli): print a refused task file once
docs: add the community files
```

[tools/check_commit_msg.sh](tools/check_commit_msg.sh) has the list of allowed types. It
also allows `spike`, for the commits of a spike. A `!`
after the type or the scope, or a `BREAKING CHANGE:` footer, marks a breaking change.

## Pull Requests

1. Make a topic branch. If you do not have write access, fork the repository first.
2. Make your change. Add or update the tests. Run `make verify`.
3. Open a pull request against `main`.
4. The CI checks must pass, and one maintainer must approve.

Keep each pull request small and on one subject. Then review is faster, and `git bisect`
is easier.

## Adding Tasks or Criteria

- Task YAML files are in `tasks/`. See
  [docs/TASK_DEFINITION_GUIDE.md](docs/TASK_DEFINITION_GUIDE.md).
- To add a criterion or a harness, see [docs/EXTENDING.md](docs/EXTENDING.md).
- The docs are published at coder-eval.com/docs by the website repository. It syncs `docs/`
  and reads the nav from `mkdocs.yml`. `.github/workflows/docs.yml` publishes only the redirect
  stub to GitHub Pages.
- A live test uses the low-cost model of its kind (`tests/live/models.py::LIVE_MODELS`). Never
  use Opus, because it costs too much. There is one exception: the two-model live case also runs a
  Sonnet sub-agent (ADR 0020#live-tests-use-haiku).

## License

When you contribute, you agree that your contribution has the
[Apache License 2.0](LICENSE). This license covers all of the project.
