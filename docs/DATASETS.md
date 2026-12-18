---
description: >-
  Fan one Coder Eval task out over a dataset — inline rows or JSONL files, row
  substitution into prompts and criteria, sampling, and suite-level scoring
  across every row.
---

# Bring Your Own Dataset

A `dataset:` block turns **one** task file into **N** independent evaluation tasks, one per
row. Write the prompt and the success criteria once, put `${row.<field>}` where a value
changes, and point the task at a list of rows. This is how Coder Eval runs benchmark-sized
suites (classification sets, skill-activation corpora, regression fixtures) without
duplicate YAML.

The fields of the `dataset:` block are in the [`Dataset` reference](TASK_REFERENCE.md#dataset).
This page tells how to use it.

## How fan-out works

The expansion happens when the plan is compiled, **before** the experiment [variants](GLOSSARY.md#variant) are
resolved. For each row:

- `task_id` becomes `<task_id>/<row_id>`, e.g. `sentiment-classification/r1`.
- `suite_id` is set to the original `task_id`, and `row_id` to the row's identifier. The
  expander sets both. You never write them: `plan` refuses a task file that sets either.
- `dataset` is cleared on the expanded task, so nothing expands it again.
- Each row-task runs in its **own sandbox** and writes its **own [replicate](GLOSSARY.md#replicate) directory**
  (`<variant_id>/<task_id>/<row_id>/<NN>/`) with its own records, as a hand-written task does.

The expansion runs before the variants resolve, so **an experiment variant cannot override
the dataset**. Every arm of an A/B sees the same rows, and that makes the comparison fair.

The rows that share a `suite_id` roll up into a suite tally in `run.json`, one per
(variant, suite), and `run.md` has a suite section for each. The fields are in the
[record format](RECORD_FORMAT.md#runjson).

## Two row sources

Set exactly one of `rows` or `paths`. Both, or neither, fails at load.

### Inline rows

Use inline rows for a small number of rows that belong with the task:

```yaml
dataset:
  rows:
    - id: alpha
      expected: "alpha"
    - id: beta
      expected: "beta"
```

### JSONL files

Use JSONL files for real datasets. Each path is **relative to the task YAML's directory**,
not to your working directory. The files are concatenated into one row stream in the
declared order:

```yaml
dataset:
  paths:
    - "datasets/sentiment.jsonl"
    - "datasets/sentiment_extra.jsonl"
```

Each line is one JSON object, with the same shape as an inline row:

```json
{"id": "r1", "text": "This product is fantastic, I love it.", "expected": "positive"}
```

## Substituting row values

A `${row.<field>}` placeholder is replaced with that row's value in exactly two places:

1. the task's `initial_prompt`, and
2. every **string leaf** of every `success_criteria` entry, at any depth.

Nothing else is substituted: not the task-level `description`, not `pre_run`, not `sandbox`.
Keep the data that changes per row in the prompt and in the criteria. A [criterion](GLOSSARY.md#criterion)'s own
`description` is a string leaf of `success_criteria`, so it **is** substituted (see the
example below).

```yaml
initial_prompt: "Classify this text: ${row.text}"

success_criteria:
  - type: "classification_match"
    path: "result.txt"
    expected_label: "${row.expected}"
    allowed_labels: [positive, negative]
    description: "Predicted label matches expected for row ${row.id}"
```

`plan` refuses these errors, so a prompt is never silently wrong. The message names the row's
index in the dataset and its id, and `plan` exits 1:

- a placeholder names a field that the row does not have: `TaskResolutionError: Dataset row 1
  (id 'r2') for task 'suite': ${row.foo}: key not found (available: [...])`;
- a placeholder resolves to a list or a dict: `… ${row.foo}: value must be a scalar
  (str/int/float/bool/None), got dict`;
- the filled task does not validate, for example a `null` row value that fills a `file_check` or
  `file_contains` `includes` entry with `""`, which every file contains.

A grade command reads its row through `${row.<id_field>}` in its own `command`, for example
`command: "python3 $REFERENCE_DIR/check.py ${row.id}"`. Its working directory is the workspace
root, so the row is not there.

A field whose value is `null` substitutes as the empty string. A classification suite uses
that shape for a negative row ("this row has no expected label"), but an explicit `""` is
more usual.

## Row identifiers

`id_field` (default `id`) names the row field that identifies the row. Its value becomes a
directory name under the [run directory](GLOSSARY.md#run-directory), so it is validated. It must match
`^[A-Za-z0-9_][A-Za-z0-9_.\-]*$` (letters, digits, underscore, hyphen and dot, not starting
with a dot or a hyphen), and it must be unique across the dataset.

```yaml
dataset:
  id_field: "case_id"     # rows carry `case_id` instead of `id`
  paths: ["datasets/cases.jsonl"]
```

The load-time errors:

| Situation | Message |
| --- | --- |
| No rows at all | `Dataset for task '<task_id>' is empty` |
| Row lacks the id field | `Dataset row <i> for task '<task_id>' missing id_field '<field>': <row>` |
| Id has illegal characters | `Dataset row id '<x>' must match ^[A-Za-z0-9_][A-Za-z0-9_.\-]*$ (letters, digits, underscore, hyphen, dot)` |
| Two rows share an id | `Duplicate dataset row id for task '<task_id>': '<x>'` |
| Both or neither of `rows` and `paths` | `Dataset must specify either 'paths' or 'rows'` / `... only one of ...` |
| `paths: []` | `Dataset.paths must be a non-empty list` |

## Sampling a subset

A full dataset is expensive. Two independent mechanisms make it smaller, and **`--sample`
wins when both apply**:

1. **`--sample N` (CLI only).** A uniform random sample of N rows over the whole dataset. The
   seed is fixed, so the same N rows come back on every run. It is a reproducible, cheap smoke
   flavor of a large suite. It is not biased across concatenated `paths`, as a first-N slice
   would be. When `N` is equal to or more than the dataset size, the whole dataset runs.
2. **Stratified: `--sample-per-stratum N` (CLI) or `dataset.sample_per_stratum: N` (YAML).**
   Keep up to N rows per stratum. A row's stratum is the value of `stratify_field` (default
   `expected_skill`). A stratum with N rows or fewer is taken whole. The CLI flag overrides the
   YAML value, so a runner can cap a dataset without an edit to the task. A row that does not
   have `stratify_field` goes into the `""` stratum. Use this sampler for classification
   suites, where a uniform draw would starve the rare strata.

!!! warning "Each new run draws a new stratified sample by default"

    When `dataset.sample_seed` is not set, the run id and the task id seed the stratified draw.
    Thus each new run **draws again**, whether the per-stratum count came from the
    YAML `sample_per_stratum` or from the CLI `--sample-per-stratum` flag. This is intentional:
    a nightly suite covers more rows over time, instead of the same rows each night.
    `run --resume` keeps the run id, so it draws the same rows and can continue the run.
    A `--run-dir` whose name has the run-id shape (`%Y-%m-%d_%H-%M-%S`) gives the run that
    name as its id, so each run into a directory of that name draws the same rows.

    Set `sample_seed` to an integer to pin one sample across runs. Do this when you compare two
    runs and the row set must stay the same (a regression bisect, or an A/B that needs the same
    rows in both arms on separate invocations). `coder-eval evaluate <task.yaml> <run_dir>`
    compiles with a new run id, so pin it also before you re-grade a stratified run that way.
    Keep it unset for recurring suites where the coverage over time is more important than a
    run-to-run comparison. `--sample N` is different: its seed is fixed.

## Suite-level scoring

On a dataset, the suite metric is usually more important than the pass or fail of one row.
Each criterion's aggregate has `count / mean / median / std / min / max`. The classification
criteria (`classification_match`, `skill_triggered`) also give the accuracy, the per-label
precision, recall and F1, and a confusion matrix.

Add `suite_thresholds` to a criterion to gate the whole suite on those aggregated metrics.
The run exits non-zero if a gate fails:

```yaml
success_criteria:
  - type: "classification_match"
    path: "result.txt"
    expected_label: "${row.expected}"
    allowed_labels: [positive, negative]
    description: "Predicted label matches expected"
    suite_thresholds:
      accuracy: 0.8
      macro_f1: 0.75
```

A criterion with `weight: 0` cannot set `suite_thresholds`. The full list of metric keys is in
the [User Guide](USER_GUIDE.md#suite-thresholds--classification-metrics). For
`skill_triggered`, see the
[Task Definition Guide](TASK_DEFINITION_GUIDE.md#skill_triggered).

## Worked example: inline rows

`tasks/dataset_example.yaml` has two rows and one criterion. It expands to
`dataset-example/alpha` and `dataset-example/beta`:

```yaml
task_id: "dataset-example"
description: "Demonstrates dataset fan-out: one task file, N sub-tasks, one per row."
initial_prompt: "Write the string '${row.expected}' into out.txt. Say nothing else."
tags: [smoke, smoke-pass, dataset]

agent:
  type: "claude-code"
  permission_mode: "acceptEdits"
  allowed_tools: ["Write"]

dataset:
  rows:
    - id: alpha
      expected: "alpha"
    - id: beta
      expected: "beta"

success_criteria:
  - type: "file_check"
    path: "out.txt"
    includes: ["${row.expected}"]
    description: "out.txt contains '${row.expected}'"
```

## Worked example: JSONL plus suite thresholds

`tasks/sentiment_classification.yaml` reads its rows from a JSONL file and gates the suite on
the aggregated classification metrics:

```yaml
task_id: "sentiment-classification"
description: "Binary sentiment classification over a 3-row dataset with one intentionally mislabeled ground truth, to exercise non-trivial P/R/F1."
tags: [classification]

agent:
  type: "claude-code"
  permission_mode: "acceptEdits"
  allowed_tools: ["Write"]

# Row 3 is intentionally mislabeled (text is clearly positive but expected=negative).
# A correct model produces: accuracy 2/3, recall(positive)=1/2, recall(negative)=1/1,
# precision(positive)=1/1, precision(negative)=1/2, f1(positive)=f1(negative)=2/3.
dataset:
  paths:
    - "datasets/sentiment.jsonl"

initial_prompt: |
  Classify the sentiment of the following text as exactly one word: 'positive' or 'negative'.
  Write only that single word (lowercase, no punctuation, no other text) to a file named result.txt.

  Text: "${row.text}"

success_criteria:
  - type: "classification_match"
    path: "result.txt"
    expected_label: "${row.expected}"
    allowed_labels: [positive, negative]
    description: "Predicted label matches expected for row ${row.id}"
    # Suite-level thresholds: evaluated against the aggregated metrics.
    # With the one intentionally mislabeled row the expected numbers are
    # accuracy=0.667, macro_f1=0.667, recall.positive=1.0.
    suite_thresholds:
      accuracy: 0.6
      macro_f1: 0.5
      recall.positive: 0.9
```

Its rows are in `tasks/datasets/sentiment.jsonl`:

```json
{"id": "r1", "text": "This product is fantastic, I love it.", "expected": "positive"}
{"id": "r2", "text": "Terrible service, would not recommend.", "expected": "negative"}
{"id": "r3", "text": "Amazing quality and excellent value for money.", "expected": "negative"}
```

Run it, or a cheap sample of it:

```bash
coder-eval run tasks/sentiment_classification.yaml              # every row
coder-eval run tasks/sentiment_classification.yaml --sample 2   # a reproducible 2-row sample
```

## See also

- [`Dataset` reference](TASK_REFERENCE.md#dataset): the fields of the `dataset:` block.
- [Record format](RECORD_FORMAT.md): the suite tallies in `run.json`.
- [A/B Experiments](AB_EXPERIMENTS.md): a dataset across several variants.
