# Sample tasks — SkillsBench

Runnable example tasks that exercise coder_eval against **real, non-UiPath**
coding and reasoning problems, so a first-time user can see a genuine
evaluation (not just a smoke test) with one command.

They are vendored from [**benchflow-ai/skillsbench**](https://github.com/benchflow-ai/skillsbench)
(Apache-2.0), pinned at commit
[`95b3e60`](https://github.com/benchflow-ai/skillsbench/tree/95b3e60de7a075090e2f9137f32e0d24da1a289b).
Each sample keeps the upstream prompt and inputs; the container base and the
coder_eval task wiring were added. Three verifiers are patched locally:

- `3d-scan-calc` grades against fixed expected values instead of deriving them
  from the agent-writable input, which closes the scan_data.stl vector
  ([#233](https://github.com/UiPath/coder_eval/issues/233)).
- `court-form-filling` never skips a check: it fails when the checkbox data or a
  field that must stay blank is missing
  ([#234](https://github.com/UiPath/coder_eval/issues/234)). Its blank-field list
  names the third trial court address field in place of a county field that the
  form does not have, and an AcroForm read or field dereference error reaches the
  test runner. The output PDF must keep the SC-100 AcroForm fields: a flattened PDF
  scores 0, even when it renders correctly. The checkboxes are read from the
  AcroForm fields only; the XFA fallback cannot parse the shipped form's datasets,
  and it gives a warning. The task environment pins newer `pypdf` and
  `cryptography` than upstream, for their security fixes; it keeps upstream's
  `PyPDF2`, a deprecated package whose advisories have no fixed release.
- `dialogue-parser` grades against fixed values from the shipped `script.txt` (every
  tenth dialogue line), not the agent-writable `/app/script.txt`
  ([#238](https://github.com/UiPath/coder_eval/issues/238)).

Each `test.sh` runs pytest on the image's own Python in isolated mode, with plugin
autoload, `conftest.py` files and ini files off, so a plugin, a `conftest.py`, an ini
file or a `pytest` that the agent planted is not loaded
([#238](https://github.com/UiPath/coder_eval/issues/238)); it installs nothing,
because each task image installs the verifier's pinned pytest and CTRF plugin. Each
grade command sets `PATH` to the system directories, so a `bash` or another tool that
the agent planted in the workspace's `node_modules/.bin` does not run.

The `court-form-filling` verifier reads the agent-writable `/root/sc100-blank.pdf` for
its input-versus-output check.

## What they do

| Task | What it exercises | Upstream |
|------|-------------------|----------|
| [`3d-scan-calc`](./3d-scan-calc) | Binary parsing + 3D geometry — decode a binary STL, isolate the largest connected component, compute mass = volume × density | [tasks/3d-scan-calc](https://github.com/benchflow-ai/skillsbench/tree/95b3e60de7a075090e2f9137f32e0d24da1a289b/tasks/3d-scan-calc) |
| [`court-form-filling`](./court-form-filling) | Document automation — fill a California small-claims court PDF form (SC-100) from a plain-text case description | [tasks/court-form-filling](https://github.com/benchflow-ai/skillsbench/tree/95b3e60de7a075090e2f9137f32e0d24da1a289b/tasks/court-form-filling) |
| [`dialogue-parser`](./dialogue-parser) | Parsing / file-format work — turn a branching script into a validated JSON graph + a Graphviz `.dot` | [tasks/dialogue-parser](https://github.com/benchflow-ai/skillsbench/tree/95b3e60de7a075090e2f9137f32e0d24da1a289b/tasks/dialogue-parser) |

## How to run them

### 1. Set up

- **Install & configure coder_eval** — follow the [top-level README](../../../README.md#installation): `make install`, then `cp .env.example .env` and set `ANTHROPIC_API_KEY`.
- **Start a Docker engine** — these samples use the `docker` sandbox driver, so a container runtime must be running (on macOS, Docker Desktop or colima).
- **Build the base image** the samples rebase onto:

  ```bash
  make docker-image
  ```

### 2. Run

```bash
# (optional) validate the specs without executing anything
coder-eval plan tasks/samples/skillsbench/*/*.yaml

# run a single sample
coder-eval run tasks/samples/skillsbench/3d-scan-calc/3d-scan-calc.yaml

# run all three
coder-eval run tasks/samples/skillsbench/*/*.yaml
```

Each task builds its container, runs the agent (Claude Sonnet 4.6 by default) in
an isolated sandbox, then scores the result with the upstream verifier (with the
local patches described above).
Budget roughly 1–3 minutes per task.

## Interpreting the results

As each task finishes, the console prints its outcome:

```
Success criteria: 1/1 passed, weighted score: 1.000
Task finished: status=SUCCESS score=1.000
```

The **score is the verifier's reward, from 0.0 to 1.0**:

- `3d-scan-calc` and `court-form-filling` are all-or-nothing — `1.0` means every check passed, `0.0` means at least one failed.
- `dialogue-parser` gives **partial credit** — the fraction of the verifier's checks that passed.

Full results are written to `runs/<timestamp>/` (also reachable as `runs/latest`):
a machine-readable `task.json` per task plus a `task.html` you can open in a
browser. Summarize a run with:

```bash
coder-eval report runs/latest
```

Typical scores with the default model (Claude Sonnet 4.6) are below. The agent
is non-deterministic, so exact numbers vary from run to run:

| Task | Typical score |
|------|---------------|
| `3d-scan-calc` | 1.00 |
| `court-form-filling` | 1.00 |
| `dialogue-parser` | ~0.83 |

The `court-form-filling` score in this table is from the upstream verifier, which
skips the checkbox checks when it extracts no checkbox data; the patched verifier
can score lower.

## How it works (brief)

- **`environment/Dockerfile`** rebases the upstream task onto `coder-eval-agent` and bakes the inputs at the paths the prompt expects.
- **`pre_run`** seeds those inputs into the agent's working directory and links the output path, so the agent's writes are captured whether it uses an absolute or a relative path.
- At scoring time a **`run_command`** criterion runs the upstream `verifier/test.sh`, staged from the task's `reference/` (with the local patches described above) and reports the reward it writes, via `score_from_stdout`.
- The optional upstream **skills** (hints) are omitted, so a score reflects the agent's own ability.

## Attribution & license

These tasks are derived from benchflow-ai/skillsbench, licensed under Apache-2.0.
The prompts, input data, and verifiers are the work of their original authors
(credited in each upstream task's `task.md`). The verifiers have
the local patches described above. See the
pinned commit above for the upstream source of truth.
