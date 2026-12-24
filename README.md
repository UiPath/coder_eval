# Coder Eval — evaluate and benchmark AI coding agents and their skills

<a id="coder-eval-evaluate-ai-coding-agents-and-their-skills"></a>

[![PyPI](https://img.shields.io/pypi/v/coder-eval.svg)](https://pypi.org/project/coder-eval/)
[![GitHub Marketplace](https://img.shields.io/badge/marketplace-coder__eval-2ea44f.svg)](https://github.com/marketplace/actions/coder_eval)
[![Claude Code plugin](https://img.shields.io/badge/claude__code__plugin-coder--eval-d97757.svg)](docs/PLUGIN.md)
[![Website](https://img.shields.io/badge/website-coder--eval.com-1f6feb.svg)](https://coder-eval.com)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/downloads/)
[![CI](https://github.com/UiPath/coder_eval/actions/workflows/pr-checks.yml/badge.svg)](https://github.com/UiPath/coder_eval/actions/workflows/pr-checks.yml)

<p align="center">
  <strong>Playwright for coding agents</strong> — one declarative test file, any agent
  runtime, a real sandbox, and a pass/fail gate in CI.
</p>

**Coder Eval** (`pip install coder-eval` / `uv tool install coder-eval`) is an open-source,
**agent-agnostic** framework for **evaluating and benchmarking AI coding agents and their
skills**, for benchmark authors, CLI builders and skill builders. It runs a real agent in a
sandbox against declarative YAML tasks, then scores the files and commands that the agent
actually produced. It supports eight harnesses: **Claude Code**, **OpenAI Codex**, **Google
Antigravity (Gemini)**, **OpenCode**, **Pi**, **Grok Build**, **Freehand**, and **Delegate** (UiPath, with the
`[uipath]` extra). To change the harness, change one field (`agent.type`); the tasks, criteria,
scoring, telemetry and reports stay the same. `coder-eval plan` warns about a setting that the
harness cannot honor, and `plan --strict` refuses it, before a token is spent.

Use it to **benchmark agents on your own domain tasks**, to **test whether a skill triggers**
in the agent you ship for, to **A/B-test Claude Code vs. Codex vs. Gemini vs. OpenCode vs. Pi**
(or model vs. model, prompt vs. prompt), and to **gate CI on coding-agent quality**. It is
**not a fixed leaderboard**: unlike SWE-bench or SkillsBench, which rank models on a shared task
set, you bring the tasks and the scoring — weighted 0.0–1.0 criteria, a `skill_triggered`
activation check, an A/B experiment layer, and per-tool cost telemetry, over the work that *you*
care about. See [How it compares](https://coder-eval.com/docs/comparison).
📚 **Full docs:** **[coder-eval.com/docs](https://coder-eval.com/docs)**.

<p align="center">
  <img src="docs/assets/hero.gif" alt="Coder Eval running the hello_date task: a sandboxed agent writes and runs a script from a YAML task, then the scored result is browsed in evalboard" width="100%">
</p>

- **Declarative YAML tasks** with pinned dependencies and clear success criteria
- **Sandboxed execution** in a temporary directory or a docker container, with resource limits
- **Weighted, continuous scoring** (0.0–1.0) with fractional credit and thresholds
- **Many criterion types**, from file checks to reference comparison and LLM-graded rubrics
- **Agent-agnostic by design**: eight harnesses today; add your own through the plugin SPI
- **Experiment layer**: A/B agent configs (models, tools, prompts) side by side, with pass@k
- **Full telemetry**: every tool call, token counts and cost, with real-time streaming

## Watch the intro

<div align="center">
  <video src="https://github.com/user-attachments/assets/6dc1c88e-e5b7-4fc5-ba9c-4b117efc8b54" controls>
    <a href="https://www.youtube.com/watch?v=Iyq-5m1CnuI">
      <img src="https://img.youtube.com/vi/Iyq-5m1CnuI/maxresdefault.jpg" alt="Video: Coder Eval — UiPath open-source framework to test AI coding agents" width="70%">
    </a>
  </video>
</div>

🔊 **Turn the sound on**: GitHub's inline player always starts muted.

▶ Also on YouTube: **[Coder Eval: UiPath open-source framework to test AI Coding Agents](https://www.youtube.com/watch?v=Iyq-5m1CnuI)**
— what the framework does, and how a run works end to end.

## What you can do with it

- **Benchmark coding agents**: score an agent across a suite of tasks with weighted scoring and pass/fail thresholds
- **Compare models and configs**: A/B-test Claude vs. Codex vs. Gemini vs. OpenCode vs. Pi, model vs. model, tool-on vs. tool-off, prompt vs. prompt, with repeats and pass@k
- **Evaluate skills**: check that an agent actually engages a target skill (`skill_triggered`) and score skill-driven suites (SkillsBench-style), on whichever harness your users run
- **Keep skills up to date in CI**: re-validate your skills on every change or on a schedule, and catch silent regressions when models, prompts or the skills themselves drift
- **Gate CI on agent quality**: run the suite in GitHub Actions and fail the build on regressions
- **Bring your own dataset**: fan one task out over many rows for larger benchmark suites
- **Catch a bad setting before you pay**: `coder-eval plan` resolves every task and names each setting that a harness cannot honor (`--strict` refuses it), with no tokens spent
- **Re-grade a paid run**: `coder-eval evaluate` scores a finished run again with changed criteria, without running the agent again

> **Keeping skills fresh?** Run Coder Eval as a scheduled GitHub Actions job so your
> skills are continuously re-evaluated against the latest model — a skill that quietly
> stops triggering surfaces as a failing criterion before your users hit it. See
> **[Tutorial 02 — Running Coder Eval in CI](docs/tutorials/02-ci-pipeline.md)**.

## Install

You need Python 3.13+ and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install coder-eval       # the `coder-eval` CLI on your PATH, in its own environment
coder-eval --version             # verify the install
```

This installs the core with the agentless `none` kind and Claude Code. Each other built-in
harness is an extra named after its `agent.type`, for example
`uv tool install 'coder-eval[codex]'`; Delegate is in `[uipath]`. `coder-eval[all]` installs every
harness. When a task needs an extra, `plan` names it or lists the extras.

To add it as a project dependency instead: `uv add coder-eval` or `pip install coder-eval`. In
a real CI gate, pin a specific released version, so that a harness upgrade cannot silently move
your results.

From a checkout (the example `tasks/` are in this repository):

```bash
git clone https://github.com/UiPath/coder_eval.git
cd coder_eval
make sync                        # uv sync with every extra the gate needs
```

In a checkout, put `uv run` in front of each `coder-eval` command below. Some extras are for a
purpose: `[codex]`, `[antigravity]`, `[opencode]`, `[pi]`, `[grok-build]` and `[freehand]` each add that harness, `[all]` adds
every harness, `[uipath]` adds the Delegate harness and the UiPath criteria, and `[harbor]` runs
coder-eval as an agent inside Harbor. Another extra, `[litellm]`, is needed for a judge that
uses the `litellm` route (the LiteLLM proxy script installs its own copy). Without them, the framework runs end to end.

## Set up the agent and its credentials

Claude Code is in the base install; each other harness is the extra in the table. The agent
runtime and its model credentials are yours to supply:

| Agent | `agent.type` | Runtime | Guide |
| --- | --- | --- | --- |
| Claude Code (default) | `claude-code` | `npm install -g @anthropic-ai/claude-code`, a separate CLI | [Claude Code](docs/agents/CLAUDE_CODE.md) |
| OpenAI Codex | `codex` | the `[codex]` extra: it pins the Codex SDK and its binary | [Codex](docs/agents/CODEX.md) |
| Google Antigravity (Gemini) | `antigravity` | the `[antigravity]` extra: it pins the SDK and its harness binary | [Antigravity](docs/agents/ANTIGRAVITY.md) |
| OpenCode (open-weight models) | `opencode` | the `[opencode]` extra and `npm install -g opencode-ai`, a separate CLI | [OpenCode](docs/agents/OPENCODE.md) |
| Pi (open-weight models) | `pi` | the `[pi]` extra and `npm install -g @earendil-works/pi-coding-agent`, a separate CLI | [Pi](docs/agents/PI.md) |
| Grok Build (xAI) | `grok-build` | the `[grok-build]` extra and the `grok` binary from x.ai, a separate CLI | [Grok Build](docs/agents/GROK_BUILD.md) |
| Freehand | `freehand` | the `[freehand]` extra and `uv tool install freehand-ai`, a separate CLI | [Freehand](docs/agents/FREEHAND.md) |
| Delegate (UiPath) | `delegate` | the `[uipath]` extra, Node.js and `@uipath/delegate-sdk` | [Delegate](docs/agents/DELEGATE.md) |

The quick start uses the default `claude-code` agent. Give it one credential:

- `ANTHROPIC_API_KEY`, in the environment or in `.env` (copy `.env.example`);
- or `CLAUDE_CODE_OAUTH_TOKEN`, a Claude Code subscription token;
- or, for a local run, your own Claude Code login (`/login` in `claude`). A local run uses your
  HOME, so the login works as in your own shell. A docker run cannot reach the macOS keychain,
  so it needs one of the two variables.

Developed on macOS; CI runs on Linux.

## Quick Start

```bash
coder-eval plan tasks/hello_date.yaml                                   # validate, no tokens
coder-eval run tasks/hello_date.yaml --model claude-haiku-5-5  # run it
coder-eval report runs/latest                                           # read the result
```

Each run writes a timestamped directory under `runs/`, and `runs/latest` points to the most
recent one. The run directory holds `run.md` (the report), `run.json` (the index) and one
directory per variant, task and replicate with the records. The
[User Guide](docs/USER_GUIDE.md#output-structure) shows the layout, and the
[Record Format](docs/RECORD_FORMAT.md) has every field.

New here? Follow **[Tutorial 01 — Your First Evaluation](docs/tutorials/01-first-evaluation.md)**.
For a CI job, see [Tutorial 02 — Running Coder Eval in CI](docs/tutorials/02-ci-pipeline.md).

## Use inside Claude Code

Coder Eval evaluates any of the supported agents, and it also ships an authoring front-end for
one of them: this repository is a **Claude Code plugin marketplace**, so the whole loop —
scaffold a suite, author a task, check whether a skill triggers, read the results — runs inside
Claude Code. The suites you author this way run on every harness:

```
/plugin marketplace add UiPath/coder_eval
/plugin install coder-eval@coder-eval
```

The plugin adds six skills: `/coder-eval:init`, `/coder-eval:check-skill`, `/coder-eval:task`,
`/coder-eval:lint-tasks`, `/coder-eval:analyze` and `/coder-eval:ci`. They drive the
`coder-eval` CLI, so install it too (`uv tool install coder-eval`). See
[Claude Code Plugin](docs/PLUGIN.md).

## Use as a GitHub Action

A composite action — on the Marketplace as
[**coder_eval**](https://github.com/marketplace/actions/coder_eval) — runs `coder-eval` as a CI
gate. It installs the pinned CLI, runs your tasks, writes a JUnit XML report, reports where its
artifacts landed, and fails the step on any task failure:

```yaml
- uses: actions/setup-node@v4      # the claude-code agent needs the Claude CLI…
  with: { node-version: '22' }
- run: npm install -g @anthropic-ai/claude-code

- uses: UiPath/coder_eval@v0       # …then run the gate (@vX.Y.Z pins exactly)
  id: eval
  with:
    args: |
      tests/tasks/**/*.yaml
      --model
      claude-sonnet-5
    env: |
      ANTHROPIC_API_KEY=${{ secrets.ANTHROPIC_API_KEY }}
```

Eight inputs, and **none of them is a `coder-eval run` flag**. The CLI has 24; GitHub silently
ignores an input that the referenced tag does not define, so a forwarding input that is mistyped
or newer than your pin gives a run that measured something else and still exits 0. A wrong CLI
flag is a hard error. So flags and task globs all go through `args`, and an input exists only
where the action does something with the value besides pass it along.

| Input | Default | Purpose |
| --- | --- | --- |
| `args` | — | Task paths/globs and every flag for `coder-eval run`, one argument per line, verbatim |
| `version` | pinned release | PyPI version, or `local` to install from the checkout |
| `extras` | — | coder-eval extras, composed into the install requirement (`litellm`, `uipath,harbor`) |
| `extra-packages` | — | Extra requirements installed into coder-eval's environment (`--with`), one per line |
| `install-flags` | — | Flags for `uv tool install`, one per line (`--prerelease=allow`, `--extra-index-url …`) |
| `env` | — | Credentials/backend passthrough: newline-separated `NAME=VALUE` pairs, exported for the run step only |
| `working-directory` | `.` | Directory every step of the action runs in |
| `run-dir` | `runs/ci` | Run directory; also where the reports are written |

Outputs: `run-dir`, `junit-path` (`<run-dir>/junit.xml`) and `run-md-path`
(`<run-dir>/run.md`). The action writes nothing to the job summary — a consumer that has to
redact the report first cannot undo a write that already happened:

```yaml
- if: always()
  run: cat "${{ steps.eval.outputs.run-md-path }}" >> "$GITHUB_STEP_SUMMARY"
- uses: mikepenz/action-junit-report@v5
  if: always()
  with:
    report_paths: ${{ steps.eval.outputs.junit-path }}
```

**Credentials and backend config** are the sole responsibility of `env`: a passthrough exported
for the run step only (never written to `$GITHUB_ENV`, so it cannot leak into later steps). Set
whatever the run needs, Anthropic or not:

```yaml
- uses: UiPath/coder_eval@v0
  with:
    args: tests/tasks/**/*.yaml
    env: |
      API_BACKEND=bedrock
      AWS_BEARER_TOKEN_BEDROCK=${{ secrets.BEDROCK_TOKEN }}
      AWS_REGION=eu-north-1
      BEDROCK_MODEL=claude-haiku-5-5
```

The step's exit code is coder-eval's own: non-zero on any failed task. See
[CI Gate & GitHub Action](docs/CI_GATE.md).

> **Agent runtime is the caller's responsibility.** The action is agent-agnostic: it installs
> `coder-eval` but no coding-agent runtime, which is why the example above starts with
> `actions/setup-node` + `npm install -g @anthropic-ai/claude-code`. The default `claude-code`
> agent needs the `claude` CLI on `PATH` before the action runs. Swap those steps for your own
> agent's runtime as needed.

> **Security.** Evaluated tasks execute agent-generated code. Do **not** run this action under
> `pull_request_target` with secrets exposed to untrusted fork PRs — use `pull_request` and gate
> on the same-repo condition, as this repository's own dogfood job does.

## Telemetry

> 📊 **Usage telemetry is on by default.** `coder-eval` sends **anonymous** usage telemetry
> (command names, outcomes, counts, durations, an anonymous install id, platform info) to help
> improve the tool. It **never** captures prompts, file contents or repository paths, and it
> prints a one-time notice on the first run. **To disable it, set `TELEMETRY_ENABLED=false`** in
> your `.env` or environment. See [Usage Telemetry](docs/USER_GUIDE.md#usage-telemetry) for
> details and how to route it to your own resource.

## Documentation

<!-- docs-index:start -->
| Guide | What's in it |
| --- | --- |
| [Tutorials](docs/tutorials/README.md) | Step-by-step walkthroughs — start here |
| [User Guide](docs/USER_GUIDE.md) | Full CLI, configuration, output, and environment-variable reference |
| [Task Definition Guide](docs/TASK_DEFINITION_GUIDE.md) | How to write a task file — agent, run limits, sandbox, criteria, scoring, templates |
| [Task Reference](docs/TASK_REFERENCE.md) | Every task and experiment field, generated from the models |
| [Criteria Reference](docs/CRITERIA.md) | Every criterion type and its fields, generated from the models |
| [Glossary](docs/GLOSSARY.md) | The words the docs and the records use, each in plain sentences |
| [Claude Code](docs/agents/CLAUDE_CODE.md) | Configuring and running the default Claude Code agent |
| [Codex](docs/agents/CODEX.md) | Running the OpenAI Codex agent |
| [Antigravity (Gemini)](docs/agents/ANTIGRAVITY.md) | Running the Google Antigravity / Gemini agent |
| [OpenCode](docs/agents/OPENCODE.md) | Running the OpenCode agent on open-weight models |
| [Pi](docs/agents/PI.md) | Running the Pi agent on open-weight models |
| [Grok Build](docs/agents/GROK_BUILD.md) | Running xAI's Grok Build agent on the direct, Bedrock or LiteLLM route |
| [Freehand](docs/agents/FREEHAND.md) | Running the Freehand agent with the Anthropic or the OpenAI provider, on the direct, Bedrock or LiteLLM route |
| [Delegate (UiPath)](docs/agents/DELEGATE.md) | Running UiPath's Delegate agent over its public SDK, with the uipath extra |
| [Run-Limit Parity](docs/agents/HARNESS_PARITY.md) | What each run_limits and agent field means on every harness |
| [A/B Experiments](docs/AB_EXPERIMENTS.md) | Compare models / tools / prompts across the same tasks |
| [Bring Your Own Dataset](docs/DATASETS.md) | Fan a single task out over a dataset |
| [Dialog Mode](docs/DIALOG_MODE.md) | Evaluate agents in multi-turn conversation via a simulated user |
| [Docker Isolation](docs/DOCKER_ISOLATION.md) | The container sandbox driver, custom images, and the grading boundary |
| [CI Gate & GitHub Action](docs/CI_GATE.md) | Run Coder Eval as a CI gate — the GitHub Action, JUnit output, exit codes |
| [Claude Code Plugin](docs/PLUGIN.md) | Install the Claude Code plugin — author, run, and analyze suites from inside the agent |
| [Extending Coder Eval](docs/EXTENDING.md) | Author a custom harness, criterion, workspace step, or model pricing through the plugin SPI |
| [Report Schema](docs/REPORT_SCHEMA.md) | How to read the results: which file holds which fact, and the consumer gotchas |
| [Record Format](docs/RECORD_FORMAT.md) | Field-level reference for plan.json, the replicate records and run.json |
| [How It Compares](docs/comparison.md) | vs. SWE-bench, SkillsBench, Harbor, OpenAI Evals, hand-rolled scripts |
<!-- docs-index:end -->

| Repo doc | What's in it |
| --- | --- |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Dev setup, quality bar, and how to contribute |
| [CHANGELOG.md](CHANGELOG.md) | What changed in each release |
| [CLAUDE.md](CLAUDE.md) | The layers and the rules, for an AI assistant that works on this repository |

## How it compares

- **vs. fixed benchmarks (SWE-bench, SkillsBench)**: they score a canonical dataset; Coder Eval
  scores *your* tasks with continuous 0.0–1.0 weighted criteria (and can still wrap a fixed
  dataset with [Bring Your Own Dataset](docs/DATASETS.md)).
- **vs. large-scale / RL harnesses (Harbor)**: Harbor targets scale and RL rollouts; Coder Eval
  targets weighted, skill-aware suites gated in CI, and `coder-eval export` writes a task in
  Harbor's format.
- **vs. model-output eval tools (OpenAI Evals)**: they grade model text; Coder Eval runs a full
  agent in a sandbox and scores the files and commands it produced.
- **vs. hand-rolled scripts**: reproducible sandboxes, weighted criteria, cost and token
  telemetry, A/B experiments and CI-ready pass/fail gates out of the box.

See the full [comparison, with sources](https://coder-eval.com/docs/comparison).

## Task Definition

A task is a YAML file: a prompt, the agent config, a sandbox, and success criteria.

```yaml
task_id: "hello_world"
description: "Create a Python script that prints Hello, World!"
initial_prompt: "Create hello.py that prints 'Hello, World!'"

agent:
  type: "claude-code"
  permission_mode: "acceptEdits"
  allowed_tools: ["Read", "Write", "Bash"]

sandbox:
  driver: "tempdir"
  python: {}

success_criteria:
  - type: "file_exists"
    path: "hello.py"
    description: "hello.py must be created"
  - type: "run_command"
    command: "python hello.py"
    timeout: 10
    description: "Script must execute successfully"
```

`agent.type` is the only harness-specific line: swap it for `codex`, `antigravity`, `opencode`,
`pi`, `grok-build` or `freehand` — or override it per run with `coder-eval run … -D agent.type=opencode` — and the same
criteria score the same way. A task can omit the `agent` section entirely: the defaults come
from the packaged default experiment (`experiments/default.yaml` in a source checkout; the installed CLI
reads its packaged copy). For the full schema and every criterion
type, see the [Task Definition Guide](docs/TASK_DEFINITION_GUIDE.md) and the generated
[Task Reference](docs/TASK_REFERENCE.md); for what each `run_limits` field means on each
harness, see [Run-Limit Parity](docs/agents/HARNESS_PARITY.md).

> **Tip:** With the [Claude Code plugin](docs/PLUGIN.md) installed, use `/coder-eval:task` to
> scaffold a task from a natural-language description, and `/coder-eval:analyze runs/latest` to
> get improvement suggestions from a completed run.

## Development

```bash
make sync      # install the project with every extra the gate needs
make verify    # format check, ruff, import contracts, pyright, the lint tests, unit tests + coverage
```

Run `make verify` before you push. CI runs the same targets in the parallel jobs of `pr-checks.yml`,
and its `quality-gate` job passes only when each of them passes, with the 80% coverage threshold.
The test steps
of `make test` and `make verify` run pytest on `PYTEST_WORKERS` workers (default 4); set
`PYTEST_WORKERS` on the `make` command line to change it. A bare `uv run pytest <file>` runs
serially.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) before you send a change, and obey the
[Code of Conduct](CODE_OF_CONDUCT.md). `CLAUDE.md` has the layers and the rules, and `docs/adr/`
has the decisions.

## Known limits & non-goals

- **Not a fixed benchmark or leaderboard**: Coder Eval scores *your* tasks and ships example
  tasks, not a canonical scored dataset.
- **Tasks execute real code**: run untrusted tasks only under the container driver (see
  [Docker Isolation](docs/DOCKER_ISOLATION.md)); the `tempdir` driver is not a security
  boundary.
- **Bring your own agent runtime and model credentials**: Coder Eval never supplies model
  access. Claude Code, OpenCode, Pi, Grok Build and Freehand are separate CLIs, and Delegate needs the `[uipath]`
  extra and its npm SDK (see [Set up the agent](#set-up-the-agent-and-its-credentials)). Supply
  the keys the runtime needs: Anthropic, Bedrock, OpenAI, Gemini, the endpoint key of Grok Build,
  or an OpenRouter key for open-weight models through OpenCode or Pi.
- **Delegate under docker needs a linux-x64 SDK install and an amd64 container** (Rosetta on
  Apple silicon); see [Delegate](docs/agents/DELEGATE.md#running-in-docker).
- **No `system_one_judge` criterion**: a task that uses it fails at `plan`. A plugin package can
  add a criterion that calls an outside grading service (see
  [Extending Coder Eval](docs/EXTENDING.md#2-criterion-checkers)).
- **Python 3.13+ only.**

## Security and changes

- [CHANGELOG.md](CHANGELOG.md) records each release.
- For security, see [Support & security](#support--security) and the
  [known limits](#known-limits--non-goals).
- The full documentation is in [docs/](docs/index.md).

## Support & security

- **Security vulnerabilities**: report privately with [SECURITY.md](SECURITY.md); never open a public issue.
- **Bugs and questions**: open a [GitHub issue](https://github.com/UiPath/coder_eval/issues).
- **Everything else**: reach the maintainers privately at **coder-eval@uipath.com**.

## Citation

If you use Coder Eval in your research, please cite it:

```bibtex
@software{coder_eval,
  author       = {Religa, Tomasz and Shanbhogue, Akshaya Vishnu Kudlu and Li, Bai and Balsells-Rodas, Carles and Ma, Tao},
  title        = {{Coder Eval}: Evaluate and Benchmark {AI} Coding Agents and Their Skills},
  year         = {2026},
  organization = {UiPath},
  publisher    = {GitHub},
  url          = {https://github.com/UiPath/coder_eval},
  license      = {Apache-2.0}
}
```

## License

© 2026 UiPath. Licensed under the Apache License, Version 2.0 — see [LICENSE](LICENSE) and
[NOTICE](NOTICE).

## Acknowledgments

Built with [Pydantic](https://pydantic.dev/), [Typer](https://typer.tiangolo.com/) and
[Rich](https://rich.readthedocs.io/), on top of the harnesses it drives — the
[Claude Agent SDK](https://github.com/anthropics/claude-agent-sdk), the
[Codex SDK](https://github.com/openai/codex), [Google Antigravity](https://antigravity.google/),
[OpenCode](https://opencode.ai), Pi (`@earendil-works/pi-coding-agent`),
[Grok Build](https://x.ai/cli), [Freehand](https://pypi.org/project/freehand-ai/) and UiPath's Delegate SDK.
