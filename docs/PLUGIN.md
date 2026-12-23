---
description: >-
  Install the Coder Eval plugin for Claude Code: six skills to scaffold, author,
  review, run and analyze evaluation suites, including an activation suite that
  measures whether your own Claude Code skills trigger.
---

# Claude Code plugin

Coder Eval ships as a **Claude Code plugin**. With it, the whole loop happens inside the agent:
scaffold a suite, author a task, check whether a skill triggers, read the results, and wire the
suite into CI.

The `UiPath/coder_eval` repository is the plugin marketplace:

```
/plugin marketplace add UiPath/coder_eval
/plugin install coder-eval@coder-eval
```

The first command registers the repository as a marketplace. The second installs the one plugin
that it hosts. The marketplace and the plugin have the same name, `coder-eval`, so the install
target is `coder-eval@coder-eval`. In the repository, the plugin is `plugins/coder-eval/`,
and `.claude-plugin/marketplace.json` names it.

## Prerequisite

**The plugin does not install the CLI.** A plugin ships skills and references, not packages.
Install the `coder-eval` binary as a separate step:

```bash
uv tool install coder-eval    # or: pip install coder-eval
```

You do not have to do this first. `init`, `task` and `check-skill` run the CLI. Each of them
runs `coder-eval --version` before it does any work. When the CLI is missing, the skill **offers
to install it and asks first**. It never installs without your approval, because the install
writes outside your repository. After the install, it checks that the CLI works. `analyze` and
`ci` do not run the CLI. `lint-tasks` needs neither the CLI nor credentials: it only reads files.

To run a suite, you also need the credentials of the agent that the tasks use. For the default
`claude-code` agent, that is `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`.

## The six skills

| Command | What it does |
| --- | --- |
| `/coder-eval:init` | Scans the repository for what is worth evaluating (Claude Code skills, an MCP server, a CLI), reports what it found, then scaffolds a task directory with one real task. |
| `/coder-eval:check-skill` | Builds and runs an activation suite for one of your skills: does the agent engage it when it should, and leave it alone when it should not? |
| `/coder-eval:task` | Turns a description in plain language into task YAML, with criteria that check the output *content*, validated with `coder-eval plan`. |
| `/coder-eval:lint-tasks` | Reviews task YAML that already exists. It reports criteria that cannot fail, prompts that leak the answer, and near-duplicate tasks, each with a fix. Read-only. |
| `/coder-eval:analyze` | Reads a finished run directory and writes `analysis.md`: systemic failure patterns, per-task findings and concrete fixes. |
| `/coder-eval:ci` | Writes a GitHub Actions workflow that runs the suite as a gate, or on a schedule to catch skill drift. |

`init` and `ci` run only when you invoke them, because scaffolding a directory and writing a
workflow are not things to do without a request. The agent can also start the other four by
itself when a request clearly asks for them.

`task` and `lint-tasks` share one bundled rubric. `task` applies it to the work that it writes,
and `lint-tasks` applies it to the files you already have. They are separate skills because
authoring needs `Write` and a review must not have it, and the frontmatter sets the tool policy
per skill. `lint-tasks` allows only `Read`, `Glob` and `Grep`, it disallows the write tools,
and its instructions forbid it to modify a file.

<a id="worked-example-does-my-skill-actually-trigger"></a>

## Worked example: does my skill trigger?

The model selects a skill almost entirely from its frontmatter `description`. You cannot see
whether that description wins the requests it should, and loses the ones it should not, until
a user complains. `check-skill` turns the question into a number.

Point it at a skill:

```
/coder-eval:check-skill .claude/skills/pdf-forms
```

Then it:

1. reads the skill's frontmatter `description`, which is the string that the model matches on;
2. designs **positive** rows (requests that the description claims to cover, in other words)
   and **distractor** rows (nearby requests that the skill should decline, especially ones that
   share its vocabulary);
3. copies the bundled activation template into your task directory as a
   [dataset-backed task](DATASETS.md), with one row per request, each scored by the
   [`skill_triggered`](CRITERIA.md#skill_triggered) criterion;
4. validates the task with `coder-eval plan`, tells you the row count and the cost, and asks
   before it runs;
5. reports recall, precision, F1 and the confusion matrix, and interprets them. Low precision
   means that the description claims too much and takes nearby requests. Low recall means that
   it claims too little, **but only after you rule out truncation and listing eviction** (see
   below).

The suite cannot guess one thing. The evaluated agent runs in a fresh workspace that holds none
of your files, so it gets no skills unless the task says where they are. The template reads that
location from an environment variable. Point it at a plugin root
(`<path>/skills/<skill-name>/SKILL.md`) or at a bare skills directory
(`<path>/<skill-name>/SKILL.md`). Both are staged. For `.claude/skills/pdf-forms/SKILL.md`,
point it at `.claude/skills`:

```bash
export SKILL_SOURCE_PATH="$(pwd)/.claude/skills"
```

If the variable is unset, or the path holds no skill, `coder-eval plan` fails with a config
error. It is an environment variable and not a path in the YAML, so the committed suite runs on
other machines and in CI.

### A low-recall result has three causes, not one

Two of the causes are budgets, not wording. Both give a number that looks exactly like a badly
written description:

- **Truncation per skill.** Claude Code joins `description` and `when_to_use` and cuts them at
  1,536 characters (the `skillListingMaxDescChars` setting). Trigger text after the cut cannot
  affect activation.
- **Eviction from the listing.** The skill listing has a character budget of about 1% of the
  model's context window, and every installed skill shares it. When the listing overflows,
  descriptions are dropped **starting with the skills you invoke least**. A new skill is rarely
  invoked, so it is the most likely one to be dropped.

Check both before you rewrite anything. `/doctor` estimates the context cost of the listing and
its biggest contributors. The Skills row in `/context` gives the listing size *after* the budget
is applied, which is what the model received. Only when the description is in the listing is
the wording the cause.

The suite is a normal task file. Keep it in your repository and run it again after each
description edit. Without a suite, a wording change is a guess. With one, the change moves
recall or it does not.

The suite gates on `suite_thresholds` (`recall.yes`, `precision.yes`), so it also works as a CI
gate. Run it on a schedule. A skill that stops triggering, because the model changed or a
description was reworded, then fails a build before a user finds it.

<a id="adopting-this-where-coder-eval-already-exists"></a>

## Adopting the plugin where coder-eval already exists

The skills work in a repository that already has a suite, not only in an empty one:

- **They discover; they do not assume.** No skill looks for `tasks/` or `runs/latest` by name.
  A skill finds YAML files with a `task_id:` key and run directories with a `plan.json`, reports
  the tree that it found, and asks when a monorepo offers more than one. You can call your eval
  tree `evals/`, or put it under `tests/`, and the skills follow it.
- **They do not scaffold over what you have.** `init` in a configured repository reports the
  inventory and stops, and points you at `lint-tasks` and `analyze`. `check-skill` looks for a
  suite that already covers the skill, and offers to extend it instead of writing a second one.
  When your repository pins a coder-eval version, the skills that run the CLI read that pin
  first and stop on a mismatch.
- **Your own tooling stays authoritative.** Plugin skills are always named
  `/coder-eval:<name>`. A command in your own `.claude/commands/` keeps its own name. Where both
  cover the same ground, prefer yours.

`task` follows the same rule for authoring. It reads what your repository declares about
writing tasks, follows it, and reports which conventions it used. The bundled rubric covers
only what no local rule covers.

## What ships with the plugin

An installed plugin is copied to `~/.claude/plugins/cache/` without its parent directories.
Thus every file that a skill reads travels with it, under `reference/`:

- `criteria.md`: every criterion type and its fields. `make generate` writes it from the
  `SuccessCriterion` model union, and the same text is [the criteria reference](CRITERIA.md).
  It cannot drift from the schema that the CLI validates against.
- `task-rubric.md`: the task-quality checklist that `task` applies to its own work and
  `lint-tasks` applies to files on disk. Can this task pass for the wrong reason? Does it grade
  behaviour or a self-report? Do its fixtures reset and clean up?
- `cli-setup.md`: how the skills that run the CLI handle a missing `coder-eval`: offer the
  install, ask first, check that it worked.
- `run-layout.md`: the run-directory contract that `analyze` reads (`plan.json`, `run.json`,
  and each replicate's `execution.json`, `trajectory.json` and `grades.jsonl`). See
  [the record format](RECORD_FORMAT.md).
- `repo-layout.md`: how a skill finds *where* your eval tree is, by content and not by name.
  All six skills read it.
- `templates/`: the activation suite that `check-skill` copies (`activation.yaml` and
  `activation-rows.jsonl`).

A run directory that coder-eval 0.12 or earlier wrote has a different layout. Convert it with
`coder-eval migrate` before `analyze` reads it.

## Related

- The plugin's own README is `plugins/coder-eval/README.md` in the repository.
- [CI Gate](CI_GATE.md): the GitHub Action that the `ci` skill writes a workflow for, with its
  inputs and JUnit output.
- [Criteria reference](CRITERIA.md) and [Task Definition Guide](TASK_DEFINITION_GUIDE.md): the
  criterion vocabulary in full.
