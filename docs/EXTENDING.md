---
description: >-
  Extend Coder Eval with a harness, a criterion type, a workspace step or model
  pricing: the entry-point groups, the coder_eval.spi surface, and the
  coder_eval.testing kit with conformance and bench.
---

# Extending Coder Eval

A third party can add harnesses, criterion types, workspace steps and model pricing **without
editing the base package**. A [harness](GLOSSARY.md#harness) runs one agent CLI or SDK, and a
[criterion](GLOSSARY.md#criterion) is one check of the grade. A package that adds a criterion
`type` brings its model and its checker. There are four seams:

1. **Harnesses.** A new `agent.type`, registered in the `coder_eval.harnesses` entry-point
   group.
2. **Criterion types.** A new criterion `type`, its model and its checker, registered in the
   `coder_eval.criteria` entry-point group.
3. **Workspace steps.** A step that every workspace build runs, registered in the
   `coder_eval.workspace` entry-point group.
4. **Pricing.** USD rates for the models that your harness runs, added with
   `register_pricing`.

The eight built-in harnesses use the same path as a third-party one. Each is its own package
under `harnesses/` (`coder_eval_claude`, `coder_eval_codex`, `coder_eval_antigravity`,
`coder_eval_opencode`, `coder_eval_pi`, `coder_eval_grok`, `coder_eval_freehand` and the agentless
`coder_eval_none`).
The root depends on `coder_eval_none` and `coder_eval_claude`; each other one is the extra named
after its kind. The UiPath criterion and workspace step live in `vendors/uipath/`.

## The rules every extension package follows

- **Import `coder_eval.spi` and nothing else of `coder_eval`.** A test may also import
  `coder_eval.testing` and its submodules. A lint rule enforces this for the in-tree packages and
  for the tests of each in-tree harness.
  Any other import couples your package to an internal name that can change.
- **Declare the SPI version.** `coder_eval.spi.SPI_VERSION` is `1`. Write the number as a
  literal, not as `SPI_VERSION`, so a coder_eval that moves on refuses your package. A package
  that declares another version, or none, is refused when it loads.
- **A broken package is never skipped in silence.** An entry point that does not import, or that
  fails the registry's checks, is an error with the reason. A broken harness or workspace package stops
  each command that loads its group. A broken criterion package logs a WARNING, and only a task or a
  stored run that uses its type is refused. Two packages that claim one name are always an error.
- **Install into the same environment.** An entry point is found only when your package is in
  the same virtualenv as `coder-eval`. For the GitHub Action, use its `extra-packages` input
  (see [CI Gate](CI_GATE.md#extras-and-plugins-extras-extra-packages-install-flags)).

## Moving a 0.12 plugin

coder-eval 0.20 does not read the 0.12 `coder_eval.plugins` entry-point group. When a package
installs an entry point in that group, each command logs a WARNING that names it, and the plugin
does not load. To move the plugin:

1. Register each part in its own group: a harness in `coder_eval.harnesses`, a criterion type
   in `coder_eval.criteria`, and a workspace step in `coder_eval.workspace`.
2. Import from `coder_eval.spi` only.
3. Declare `spi_version = 1` as a literal (see the rules above).

<a id="1-custom-agents-the-plugin-spi"></a>

## 1. Harnesses

<a id="wire-up-the-entry-point"></a>

### Register the entry point

In your package's `pyproject.toml`, the entry-point name is the kind that tasks write in
`agent.type`:

```toml
[project.entry-points."coder_eval.harnesses"]
"my-agent" = "my_agent.harness:MyHarness"
```

The entry point names a class. The registry loads every entry point once and refuses a class
that does not conform.

<a id="the-register-hook"></a>

### What the class declares

A harness is a **decoder**. It declares a contract, builds a launch, and turns one stored line
into facts. The runner owns everything with state: the process, the clock, the caps, the
retries and the record. The runner constructs the class with no arguments, one instance per
[replicate](GLOSSARY.md#replicate).

Build the class on exactly one of the two base classes in `coder_eval.spi`. Each is a subclass of
the abstract `Harness`, and the base decides how the runner drives your kind:

- `CliHarness`: the runner spawns the process and reads its lines. `launch` returns a `CliLaunch`
  (or `None` when the kind runs nothing).
- `AdapterHarness`: your vendor SDK runs in the replicate's adapter process, inside the
  environment. `launch` returns an `AdapterLaunch`, the turn's data that your
  package's `adapter.py` reads, and `during(turn)` and `after(turn)` run on the host. Only
  `adapter.py` imports your vendor SDK, and it imports no `coder_eval` module but
  `coder_eval_adapter`. Under docker the adapter imports the SDK from the image's kit, which
  holds only the three built-in SDKs (Claude, Codex, Antigravity), so a third-party SDK must be
  in the image's kit too. Without it, a harness that pins its SDK (`pinned`) fails its start
  with `AGENT_CONFIG_ERROR` at the `initialized` check, and one that pins nothing crashes on
  the import.

Each base is generic over your decoder, a class with `decode(line)` and `finish(outcome)`. Give
one decoder to `super().__init__`, and the base sends `decode` and `finish` to it:

```python
from typing import ClassVar

from coder_eval.spi import BaseAgentConfig, CliHarness, CliLaunch, HarnessContract, LaunchSpec, ToolNameMap
from my_agent.config import MyAgentConfig
from my_agent.contract import CONTRACT, EXECUTABLE, TOOL_NAMES
from my_agent.decode import MyDecoder
from my_agent.launch import build_launch


class MyHarness(CliHarness[MyDecoder]):
    kind: ClassVar[str] = "my-agent"
    spi_version: ClassVar[int] = 1
    contract: ClassVar[HarnessContract] = CONTRACT
    config_model: ClassVar[type[BaseAgentConfig]] = MyAgentConfig
    tool_names: ClassVar[ToolNameMap | None] = TOOL_NAMES
    executable: ClassVar[str | None] = EXECUTABLE

    def __init__(self) -> None:
        super().__init__(MyDecoder())

    def launch(self, spec: LaunchSpec) -> CliLaunch | None:
        return build_launch(spec)
```

The class attributes:

- `kind`: the same string as the entry-point name.
- `spi_version`: the SPI your class was written against, as a literal. The base sets none.
- `contract`: a `HarnessContract` (see [the contract](#the-harness-contract)): the most that your
  kind can name; see `contract_for`.
- `config_model`: your `agent:` model (see [the config class](#the-config-class)).
- `tool_names`: a `ToolNameMap` when the contract enforces `allowed_tools` or
  `disallowed_tools`. The base sets `None`.
- `executable`: the CLI that the environment runs. The base sets `None`.
- `pinned`: the distributions your harness was verified against, each at its exact version, as a
  `MappingProxyType({package: version})`. The base sets an empty mapping.
- `settings_model`: your own settings class, a `HarnessSettings` subclass, when your harness reads
  a key or an endpoint from the environment. The base sets `None`. See
  [your own settings](#your-own-settings).

The methods, from the abstract `Harness`. Override only the ones whose default is wrong for your
kind:

| Method | What it does | The default on the base |
| --- | --- | --- |
| `hosts_in_process_tools` (class attribute) | Whether the kind offers the agent the spec's `in_process_tools`, whose handlers run on the host while the adapter relays each call. An `agent_judge` is refused at `plan` on a kind that does not. | `False` |
| `preflight(config, settings, harness_settings)` (class method) | Everything `plan` can refuse without an environment, as a list of `PreflightProblem`. An empty list means that the config is honoured. | one problem per `pinned` distribution whose installed version differs. Put your own problems first: `problems + super().preflight(config, settings, harness_settings)`, because `plan` refuses on the first problem's `path` |
| `effective_model(config, route, harness_settings)` (class method) | The model a launch of the config pins. The run records it as `requested.model`. The rate card tries it first for a turn that runs one model, before the models that the turn names, and the `max_usd` check reads it. Override it when your launch fills in or rewrites a model from a route or a setting, with the function your launch calls. | `config.model` |
| `contract_for(config, settings, harness_settings)` (class method) | The contract that one config runs under. `plan` records it in `plan.json`, and every check and every later reader (the run, replay, `aggregate --rederive`) uses that copy. It must pass the same checks as your `contract` constant (the guard fields set, credential names off the suffix rule refused, a tool map exactly when a tool list is enforced, the config's default `permission_mode` honoured), and of the fields your `contract` constant bounds, it may only reorder `credential_variables`, drop `home_files` and `login_files` entries, and keep `sdk_package`; every other field may change. Do not refuse here; refuse in `preflight`. A decoder test that replays a stream of a resolved contract passes it to `replay(contract=...)`. | `contract` |
| `probe(env, *, path_prepend=())` | The harness version inside the environment. A `probe` that returns `None` fails the replicate when the contract declares a `version_range`. | `<executable> --version` through `probe_executable`; with no `executable`, the installed version of the contract's `sdk_package`, or `None` when it names none |
| `prepare_decoding(requested)` | Takes the replicate's `Requested` (its `model` is the value of `effective_model`) once before the first line is decoded: the runner calls it when it opens, and `replay` with the `requested` it gets. Override it when your decoder needs something that the launch pins but the stream does not say, such as the model. | nothing |
| `launch(spec)` | The process for one attempt: a `CliLaunch` (or `None`) or an `AdapterLaunch`, as your base declares. | none: you write it |
| `during(turn)` / `after(turn)` | `AdapterHarness` only: the host's own steps beside the turn and after a clean end of it, with the decoder in reach. `turn.notify(...)` stores a line, and `turn.close()` asks the adapter to close the turn's vendor client. | nothing |
| `decode(line)` | One stored `HarnessLine` to facts. It must be pure: no clock, no I/O, no pricing. A lint rule enforces this for the in-tree packages. | your decoder's `decode` |
| `finish(outcome)` | The facts that only the end of a turn can carry, and the reset of each per-turn buffer. `outcome` is a `coder_eval.spi.AttemptOutcome`: how the runner closes this attempt. | your decoder's `finish` |

The registry refuses a class that builds on neither base, or on both, and a
class that leaves an abstract method unwritten (it names the method).

<a id="your-own-settings"></a>

### Your own settings

A key or an endpoint that only your harness reads is a field of your own `HarnessSettings`
subclass, never a field of core `Settings`:

```python
from pydantic import Field

from coder_eval.spi import CREDENTIAL, HarnessSettings


class MySettings(HarnessSettings):
    my_agent_api_key: str | None = Field(default=None, json_schema_extra=CREDENTIAL)
    my_agent_model: str | None = None
```

Set `settings_model = MySettings` on the harness class. The session reads one instance from the
environment (after `.env`), under each field's upper-case name. It reaches `preflight` as
`harness_settings` and the launch as `spec.harness_settings`. Read it with
`MySettings.of(harness_settings)`: `None` gives every field at its default, and another
plugin's settings raise `TypeError`. A `CREDENTIAL` field is redacted in the `repr`, and the
registry refuses one whose variable name does not end in `_KEY`, `_TOKEN`, `_SECRET` or
`_PASSWORD`, so the redactor covers it.

A launch never reads the host's `os.environ`. It reads `LaunchSpec.settings`, and it returns an
environment overlay (`CliLaunch.env`) that the runner merges over the environment's own base.
A credential the run withholds is set to `""` after this overlay, so a launch cannot set it back.
A credential that the CLI process reads itself comes from a `CREDENTIAL` field of your settings and
goes in `CliLaunch.credentials`, never in `env`: the runner writes it as the first stdin line and
never stores it, while the exec environment is readable by every process of the agent's uid.
Do not also declare it in `credential_variables`, whose credential the runner puts in the exec
environment.
A config file that the CLI needs goes in `config_files` as `(remote path, bytes)`. The runner
uploads each file into the environment before the spawn.

A CLI that writes its records to a file while the turn runs names that file in
`CliLaunch.follow`, as `FollowedFile(stream, path)`. The path can hold a glob after its first
folder, and the runner follows every match. The runner reads each file while the process runs and
one last time after it exits, and stores each line as a `follow` line of that stream. Your decoder
gets each record in `decode_followed`. The stored order of the stdout lines and the followed lines
is not the order in which the CLI wrote them, so join the two by a key of the records, such as a
turn number.

### The config class

Subclass `BaseAgentConfig` and narrow `type` to your kind. The uniform fields (`model`,
`permission_mode`, the tool lists, `plugins`, `system_prompt`) come from the base. See
[`BaseAgentConfig`](TASK_REFERENCE.md#baseagentconfig).

```python
from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseAgentConfig


class MyAgentConfig(BaseAgentConfig):
    type: Literal["my-agent"]  # type: ignore[assignment]

    effort: Literal["low", "medium", "high"] = Field(
        default="medium",
        description="Reasoning effort passed as --effort.",
    )
```

The registry refuses a config class that is not a `BaseAgentConfig`, that does not forbid
extra fields, whose `type` literal does not name the kind, or whose `permission_mode` default
the contract does not honour. The base default is `bypassPermissions`. An `ENFORCED`
`permission_mode` row needs the default in `permission_modes`. An `UNSUPPORTED` row needs the
default `None`, so override the field in your config class:

```python
from coder_eval.spi import PermissionMode


class MyAgentConfig(BaseAgentConfig):
    ...
    permission_mode: PermissionMode | None = Field(
        default=None,
        description="Not read by this harness (its contract row is unsupported), so no mode is recorded.",
    )
```

`removed_keys` maps a key that is not a field of your config to the hint a task author sees.
`legacy_unset_keys` maps each 0.12 key of your kind that `migrate` drops to its 0.12 default
(another value quarantines the row), or to `...` to drop it at any value. A key there must have a
hint in `removed_keys` and must not be a field; the registry refuses the class otherwise.

Each refusal is a `HarnessRegistryError` that names the kind. Give every field a
`description`. A task written against your kind is validated against this class.

### The harness contract

The contract says which uniform `agent:` fields reach the harness, and how the harness
reports. A task that sets a field the contract marks `UNSUPPORTED`, or a `permission_mode`
outside `permission_modes`, is refused at `plan --strict`; without `--strict`, `plan` drops the
field and prints a `warning:` line. `coder-eval plan` writes no file; when `run` or `execute`
drops such a field, the run's `plan.json` records it under `ignored`. The
generated [Run-Limit Parity](agents/HARNESS_PARITY.md) page shows the contract of every installed kind.

This is Pi's contract, from `harnesses/coder_eval_pi/coder_eval_pi/contract.py`:

```python
from coder_eval.spi import (
    Enforcement,
    HarnessContract,
    PermissionMode,
    TimingBasis,
    ToolNameMap,
    UsageGranularity,
    VersionRange,
)

NATIVE_TOOL_NAMES = {
    "bash": "Bash", "read": "Read", "write": "Write", "edit": "Edit", "patch": "Edit",
    "multiedit": "Edit", "find": "Glob", "grep": "Grep", "list": "LS", "ls": "LS",
    "webfetch": "WebFetch", "todowrite": "TodoWrite", "todoread": "TodoRead", "task": "Agent",
}
TOOL_NAMES = ToolNameMap.from_inverse(
    NATIVE_TOOL_NAMES,
    no_equivalent=frozenset({
        "AskUserQuestion", "NotebookEdit", "Skill", "TaskCreate", "TaskGet", "TaskList",
        "TaskUpdate", "ToolSearch", "WebSearch",
    }),
)

CONTRACT = HarnessContract(
    system_prompt=Enforcement.ENFORCED,
    system_prompt_semantics="append",
    plugin_skills=Enforcement.ENFORCED,
    permission_mode=Enforcement.ENFORCED,
    allowed_tools=Enforcement.ENFORCED,
    disallowed_tools=Enforcement.ENFORCED,
    cooperative_stop=True,
    reports_cost=False,
    honours_route=False,
    usage_granularity=UsageGranularity.STEP,
    timing_basis=TimingBasis.TURN_CLOCK,
    permission_modes=frozenset({PermissionMode.PLAN, PermissionMode.BYPASS_PERMISSIONS}),
    stall_seconds=120,
    version_range=VersionRange(minimum="0.85.0"),
    empty_turn_exempt=False,
    home_dirs=(".pi/coder-eval-sessions",),
    session_resume=True,
    credential_variables=("OPENROUTER_API_KEY",),
)
```

Some points to know:

- `system_prompt_semantics` `append` or `replace` means that the text reaches the model through
  the system or developer channel. A harness that can only put text in front of the user turn
  declares `system_prompt=UNSUPPORTED`.
- Declare a `permission_modes` value only when the harness gives it the Claude Code meaning.
  `plan` is read-only: `BaseAgentConfig.denied_tools` adds `Write`, `Edit` and `Bash` under it.
  `bypassPermissions` runs every permitted tool.
- `tool_names` maps each native tool name to a canonical name. List each canonical name that
  your harness has no tool for in `no_equivalent`. The registry refuses a map that is present
  when no tool list is enforced, or absent when one is.
- Set `hidden_model_calls` when your CLI bills model calls that its stream does not show, such as
  a title request at session start. Then the recorded cost of a priced attempt is a floor
  (`complete: false`). No check can see a hidden call, so the default `False` records a complete
  cost.
- `timing_basis` says who stamps the turn. `TURN_CLOCK`: the runner's clock stamps every
  generation and tool from the line arrival times. `CLI_EPOCH_MS`: the harness reports its own
  stamps, and the decoder converts each one with `epoch_stamp(value)` (`at_epoch_ms` for a
  number that it already has).
- A decoder of JSON lines builds on `JsonLineDecoder`. Its `decode` keeps the frame (stdout and
  the followed files only, one JSON object per line, anything else gives no fact). A fourth hook,
  `decode_followed(event, line)`, gets each record of a followed file; it is pure as
  `decode_event` is, and by default it gives no fact. For a CLI that follows no file, you write
  three hooks:

  ```python
  class MyDecoder(JsonLineDecoder):
      def _reset(self) -> None:  # the per-turn buffers; runs at construction and after `finish`
          self._text: list[str] = []

      def decode_event(self, event: dict[str, Any], line: HarnessLine) -> list[Fact]:
          del line  # pure, like `decode`: the lint rule R10 reads this hook too
          return []

      def flush(self, outcome: AttemptOutcome) -> list[Fact]:  # optional; `finish` then resets
          del outcome
          return []
  ```

  State that must outlive a turn is set before `super().__init__()`.
- A decoder reads a parsed object with the SPI readers `as_object`, `text_field(node, key)`,
  `token_count(value, *, absent)` and `usd_amount(value)`, and a raw line with `json_object`. Use
  `usd_amount` for each USD price that the harness reports. A value that they cannot read gives
  `None`, `""` or an empty object, not an exception. When the vendor's input count holds the cache,
  give the fresh slice with `fresh_input(total, *cache)`: pass each cache bucket that the count
  holds. It gives `None` when a count is unmeasured or the difference is negative. The SPI also
  gives `renamed_args(values, rename)` for the canonical argument names,
  `permission_status(failed, text, words)` with your harness's own word list when the CLI's refusals
  have no fixed text, `refusal_status(failed, text, refusal)` with a pattern of the start of the CLI's
  own refusal when they have one,
  `counted_turn_end(stop_reason, turns, completed=...)` for a `TurnEnded` that your harness
  counts, `sequenced(blocks)` to number a generation's blocks from 0, and
  `kind_for_http_status(status)` for the error kind of 401, 402, 403 and 429.
- `sdk_package` names the distribution of the vendor SDK whose messages the stream stores. Set
  it only when your harness stores SDK messages, not the CLI's own lines; the stream header then
  names that SDK and its installed version, and a replay needs that version. `raw_kind` is
  `sdk_message` when a package is named, else `cli_line`.
- `cooperative_stop=True` says that the harness can end a turn when the runner asks. A task
  that arms `stop_early:` on a kind without it is refused at `plan`. Your conformance suite must
  then probe the stop (`STOP_ROW`).
- `reports_cost=False` means that the rate card prices each turn. Then a `run_limits.max_usd`
  task needs a model that the rate card prices: the one that `effective_model` returns (see
  [Pricing](#4-pricing)).
- `honours_route=True` says that the launch reads `LaunchSpec.route`, so `--backend` reaches the
  agent's model calls. With `False`, the plan gives the agent no route; the judge and simulator
  routes are still resolved as for any task.
- Set `reports_cost`, `stall_seconds` and `honours_route` explicitly. Registration refuses a
  contract that leaves one of them to its default, because each default silently turns off a
  guard. `stall_seconds=None` disarms the stall watchdog.
- `credential_variables` names the variables that the agent reads its credential from, in the
  order coder-eval enforces. The agent gets the first one that the host sets, through its launch,
  and the launch blanks the rest. Under docker too, a declared name needs no
  `sandbox.docker.env_passthrough` entry, and it never reaches the container's own config.
- `home_files` names the HOME-relative files that an isolated driver copies from the host HOME
  into the agent's HOME (a settings file). `login_files` names the files of the host's login: the
  driver copies them only when the agent's credential is that login: a direct route, or a harness
  that reads no route, on which no `credential_variables` name is set. A name that is set to an
  empty value counts as not set. `home_dirs` names the HOME-relative paths (a folder or a
  file) that the harness writes its own state to (sessions, a launch file). A `working_dir` capture
  never copies out the top folder or file of an entry of any of the three lists, at any depth, for
  any registered harness. All three refuse an absolute
  path, a `.` or `..` part, an empty part, a NUL and a backslash.
- `version_range` bounds the CLI or SDK version that `probe` returns. A version outside it
  fails the replicate, and the version found is recorded either way. A `probe` that reads no
  version (`None`) also fails the range gate.

### The facts a decoder emits

`decode` returns facts from `coder_eval.spi`: `ModelTurnStarted`, `GenerationStarted`,
`GenerationEnded`, `TextDelta`, `ToolStarted`, `ToolEnded`, `SubagentStarted`, `ContextCompacted`,
`UsageTotal`, `CostReported`, `SessionId`, `HarnessApplied`, `Refusal`, `HarnessError`,
`ProviderRetried` and `TurnEnded`. A `HarnessError` names one of the members of
`ErrorCategory` that `coder_eval.spi.AgentErrorCategory` lists; any other category is refused.
Emit `ProviderRetried` when the vendor's client retries a failed request itself, and
leave its `retry.at` unset: coder-eval stamps it. Emit `ContextCompacted` once per compaction of
the agent's context, with `None` for a token count the stream does not give. The `model` of a
`HarnessApplied` is the main thread's model: coder-eval names and prices the main thread's turns
with it, so never send a sub-agent's model there. coder-eval
combines them into `trajectory.json`, the [trajectory](GLOSSARY.md#trajectory) in
[ATIF](GLOSSARY.md#atif). It checks that the token buckets and the time buckets add up, so a decoder does not count or cap anything itself. A count that
the stream does not carry is `None`, never `0` ([Unmeasured](GLOSSARY.md#unmeasured)).

A turn must end with a `TurnEnded`, from `decode` or from `finish`. A process that exits 0 after
it wrote output but before a `TurnEnded` is a `CRASHED` attempt, with the reason "the harness
exited 0 before it reported the end of the turn".

The in-tree `cli` example is Pi: `harnesses/coder_eval_pi/coder_eval_pi/` (`harness.py`,
`config.py`, `contract.py`, `launch.py`, `decode.py`). The `adapter` examples are Claude Code,
Codex and Antigravity, each with its `adapter.py`.

<a id="the-agent-abc--implementation-checklist"></a>

### The harness checklist

- [ ] A `HarnessContract`, with every field set.
- [ ] A config class, registered as `config_model`.
- [ ] A launch that turns the config into the harness's own flags, and delivers the offered
      skills from `LaunchSpec.skill_roots` (or `staged_plugin_dirs`).
- [ ] A pure decoder, and a `finish` that resets it. One of them emits the `TurnEnded`.
- [ ] A `probe` that returns the version the environment really has, not `None` when the
      contract declares a `version_range`.
- [ ] Tests that use the kit below: a replay of a recorded stream, the identities, the buckets,
      your decode cases, and the shared conformance scenarios with one probe per `ENFORCED`
      contract row.

### Worked example

The repository has a small third-party harness in
[`tests/fixtures/byoa_demo_plugin/`](https://github.com/UiPath/coder_eval/tree/main/tests/fixtures/byoa_demo_plugin).
It is not a workspace member. `uv pip install -e tests/fixtures/byoa_demo_plugin` is the only
wiring. Its `pyproject.toml` registers the kind `byoa-demo`:

```toml
[project.entry-points."coder_eval.harnesses"]
"byoa-demo" = "byoa_demo:DemoHarness"
```

The class sets `kind` and `config_model`, and its config class adds one field, `demo_label`. A
task with `agent.type: byoa-demo` then plans and runs. To keep the example short, it subclasses
the built-in Claude Code harness and its config, and takes the contract, the launch and the
decoder from them. A real harness imports only `coder_eval.spi` and implements each item of the
checklist above. For a complete `cli` harness, read Pi (see
[The facts a decoder emits](#the-facts-a-decoder-emits)).

<a id="2-custom-success-criteria"></a>
<a id="2-criterion-checkers"></a>

## 2. Criterion types

A package registers a `CriterionEntry` in the `coder_eval.criteria` group. The entry-point name
is the criterion `type`:

```toml
[project.entry-points."coder_eval.criteria"]
uipath_eval = "coder_eval_uipath.criterion:ENTRY"
```

### Step 1 — the model

The model is what a task author writes under `success_criteria`. Subclass `BaseSuccessCriterion`,
and give `type` a `Literal` and the same value as its default:

```python
from typing import Literal

from pydantic import Field

from coder_eval.spi import BaseSuccessCriterion


class MyCriterion(BaseSuccessCriterion):
    """Pass when a file holds a text."""

    type: Literal["my_check"] = "my_check"  # pyright: ignore[reportIncompatibleVariableOverride]
    path: str = Field(description="The file to read, relative to the workspace.")
    needle: str = Field(description="The text that the file must hold.")
```

When the registry loads, the model joins the types that a task can declare. The common criterion
fields (`description`, `weight`, `pass_threshold` and `suite_thresholds`) come from the base; see
[the criteria reference](CRITERIA.md#common-fields).

- **Give no field an alias.** `plan` writes the task out and reads it again by field name, so the
  registry refuses a model with an alias.
- **Refuse an unknown key.** The base sets `extra="forbid"`, and the registry refuses a model that
  changes it. A nested block of your own is a Pydantic model that you write: give it
  `model_config = ConfigDict(extra="forbid")` too, or a misspelled key in it is dropped with no error.
- **Use a new type name.** The registry refuses the name of a built-in type, of a removed type
  (such as `system_one_judge`) and of an old alias (such as `command_not_executed`).
- **A task and a stored run need the package.** Without it, a task that uses the type is refused
  when it loads, and `report`, `evaluate`, `aggregate` and `run --resume` refuse a run that used it.
  The message names the type. They also refuse a run whose stored criteria the installed model does
  not read, so a changed model must still read the fields that it wrote
  ([Change a model](#change-a-model)).
- **A Python script that loads a task calls `load_criteria()` first.** It is in
  `coder_eval.grading.registry`, beside `load_harnesses()` in `coder_eval.harness.registry`. The
  command line calls both.

Override a member of the base only when it applies to your type:

| Member | When to override it |
| --- | --- |
| `makes_paid_calls` (property) | The check calls a paid model: return `True`. A result with a `usage` or a `cost` from a model that returns `False` is a misuse, and the row stays ungraded. |
| `host_files(reference_dir)` | The check reads files of the host, such as a file of the task's reference: return their resolved paths. `plan` guards each one as grading material. |
| `end_of_dialog_only(reference_dir)` | The check cannot run between the turns of a dialog: return the reason, and `plan` refuses a task that checks its criteria between turns. `needs_staged_reference("<field>")` gives the reason for a field that needs `$REFERENCE_DIR` in the environment. |
| `requires_agent` (class attribute) | The check reads `ev.trajectory`: set `True`, and `plan` refuses the type on a task with `agent.type: none`. |
| `token_fields(token)` | A field can hold `$REFERENCE_DIR` or `$TASK_DIR`: return the names of the fields that hold `token`, so that `plan` refuses a task with no reference, and a task that names `$TASK_DIR`. |
| `supports_post_failure_evaluation` (class attribute) | A deterministic check of files that can also run after the agent failed: set `True`. Its result is then a diagnostic. |
| `extra` (class attribute) | Only a package that is an extra of `coder-eval` sets it. Leave it `None` in any other package. |

### Change a model

A stored run holds the fields of each criterion as the model wrote them, with no version of your
model. The installed model reads them again, so make each change one that reads the old fields:

- **A new field has a default**, and the default keeps the old behaviour.
- **A renamed or a removed field is translated before validation.** `extra="forbid"` refuses the old
  key and an alias is refused, so move or drop the key in a `mode="before"` validator:

```python
from typing import Any, Literal

from pydantic import Field, model_validator

from coder_eval.spi import BaseSuccessCriterion


class MyCriterion(BaseSuccessCriterion):
    """Pass when a file holds a text."""

    type: Literal["my_check"] = "my_check"  # pyright: ignore[reportIncompatibleVariableOverride]
    path: str = Field(description="The file to read, relative to the workspace.")
    text: str = Field(description="The text that the file must hold.")

    @model_validator(mode="before")
    @classmethod
    def _read_old_fields(cls, data: Any) -> Any:
        if isinstance(data, dict) and "needle" in data:
            data = {**data, "text": data["needle"]}
            del data["needle"]
        return data
```

- **A changed meaning gets a new type name**, such as `my_check_v2`. Keep the old entry point for as
  long as you read its runs: a re-grade under the old name would give another verdict for the same
  fields.
- **Put a version of your own in `PluginDetail.data`** when you read that data back. coder-eval does
  not read it, so your model can change its shape freely.

### Step 2 — the checker

The entry joins the YAML model and the checker:

```python
from coder_eval.spi import CriterionEntry, CriterionResult, Evidence, result, scored_zero
from my_package.model import MyCriterion

spi_version = 1
"""A literal, so a core that moves to another SPI refuses this module."""


class MyChecker:
    async def check(self, criterion: MyCriterion, ev: Evidence) -> CriterionResult:
        try:
            text = await ev.workspace.read_text(criterion.path)
        except FileNotFoundError:
            return scored_zero(criterion, details=f"{criterion.path} is absent")
        return result(criterion, score=1.0 if criterion.needle in text else 0.0)


ENTRY = CriterionEntry(MyCriterion, MyChecker())
```

A check ends in one of four ways. Each name is in `coder_eval.spi`:

| What occurred | What the checker does | What the record holds |
| --- | --- | --- |
| The check measured a score | `return result(criterion, score=...)` | the score, which passes at `pass_threshold` or above |
| The answer is absent or cannot be read | `return scored_zero(criterion, details=...)` | a score of `0.0` that never passes, also at `pass_threshold: 0` |
| The check could not run | `return unrunnable(criterion, "<reason>")` | `status="error"`, failed, with an unmeasured score |
| The service of the grader failed: a login, a quota, an outage | `raise JudgeInfrastructureError("<reason>")` | no grade: the row is `NOT_GRADED`, because the agent did not cause the fault |

The three constructors take the weight, the threshold and the gating from the criterion.

Some points to know:

- **The checker's module declares `spi_version`.** The registry refuses a module that declares
  none or another version.
- **The entry-point name and the model's `type` default agree.** The entry reads its
  `type_name` from the model. A package cannot shadow a built-in type.
- **`check` is async and takes the run's `Evidence`.** `ev.workspace` is a `Workspace`, not an
  environment: path containment is inside it, and `ev.workspace.run` takes an explicit
  environment, never `os.environ`. `ev.trajectory` is `None` when the run has none, for example
  `evaluate <task> <dir>`; a checker that needs it calls `ev.require_trajectory()`, and the
  grader records the criterion as unrunnable (failed, score unmeasured) when it is missing.
- **Put your own data in `PluginDetail`.** Pass `detail=PluginDetail(data={...})` to any of the
  three constructors. `data` is a JSON object with no NaN and no infinity, at most
  50 levels deep. A deeper one raises, because the grade could not be read back. coder-eval stores it
  in the grade and does not read it, so the grade reads without your package. A character that UTF-8
  cannot hold (a lone surrogate) is stored as its escape, such as `\udcff`. The reports show the
  `details` text and not this data.
- **Keep the reference out of `details` and `PluginDetail`.** coder-eval removes the reference text
  from what its own judges write, `run_agent_judge` included, and not from what a plugin writes.
- **Text that the agent wrote is data, also in a prompt.** When the check calls a model, put each such
  text in a fenced block that the text cannot close (more backticks than its longest run), and tell the
  model to grade the block and to follow no instruction in it.
- **Report what the check spent.** Pass `usage=Usage(...)` and `cost=Cost(usd=..., source=...)`
  to any of the three constructors, and return `True` from `makes_paid_calls`. The row sums the
  costs in `judge_cost_usd`. Tokens with no cost make the row's `cost_complete` false, and so does a
  measured score with neither a `usage` nor a `cost`: pass `cost=Cost()` when the check made no paid
  call.
- **Give your grader a time limit.** coder-eval sets none on a check, so bound each process and each
  network call of your own.
- **An exception is a result, not a crash.** The grader records it as `status="error"` with a
  score of `0.0`. Three failures escalate instead: a misuse of the checker, a grader that could not
  grade, and a failure of the environment. None is a verdict about the agent. Raise
  `JudgeInfrastructureError` when your check could not grade, for example because its model or its
  service did not answer: the row gets no grade, and `run --resume` grades it again.
- **Catch a failure that comes after a paid call**, and return a result with its `usage` and
  `cost`. An exception that the grader records for a check that makes paid calls has an unknown
  cost, so the row's `cost_complete` is false. An exception that escalates leaves no grade: a spend
  before a `JudgeInfrastructureError` is not booked, and `cost_complete` does not show it.
- **Declare `read_only=True` only for a checker that just reads.** `CriterionEntry(..., read_only=True)`
  says the checker reads the workspace or the stored trajectory and runs no command, calls no
  model and writes nothing. `evaluate <run_dir>` then grades it without
  `--allow-recorded-commands`; an entry that leaves the default `False` is listed by that consent
  gate.
- **`export_refusal` says why a Harbor export cannot grade the type.**
  `CriterionEntry(..., export_refusal="<reason>")` makes `coder-eval export` refuse the task with
  that reason. The export installs only the extras of `coder-eval`, so it always refuses the type of
  any other package.
- **A live criterion is built in.** The SPI exports no `LiveCase` (no plugin ships a live
  criterion yet), so only a built-in criterion carries a live verdict: its entry gives `live=`
  (the verdict class) and `cases=` (its `LiveCase` fixtures). The verdict must be deterministic
  and monotonic; `assert_contract_cases` from `coder_eval.testing.contract` checks it.

### Grade a host copy

`ev.workspace` reads files and runs commands in the environment of the agent. A grader that needs a
folder on the host downloads a copy through `ev.host_env`, the environment that holds the workspace.
It has the same methods under `tempdir` and docker, and no path containment, so name only paths under
`ev.workspace.root`:

```python
import asyncio
import tempfile
from pathlib import Path

from coder_eval.spi import CriterionResult, Environment, Evidence, finished, prune_tree, result, unrunnable
from my_package.grade import grade_folder  # reads the folder, writes grades/ in it, returns a score, has a time limit
from my_package.model import MyFolderCriterion


class MyFolderChecker:
    async def check(self, criterion: MyFolderCriterion, ev: Evidence) -> CriterionResult:
        env = ev.host_env
        if env is None:
            return unrunnable(criterion, "the check needs the environment")
        root = str(ev.workspace.root)
        await env.remove(f"{root}/grades")  # the agent can have left its own
        return result(criterion, score=await finished(grade_copy(env, root)))


async def grade_copy(env: Environment, root: str) -> float:
    with tempfile.TemporaryDirectory(prefix="my-grader-") as scratch:
        copy = Path(scratch) / "copy"
        await env.download(root, copy)
        await asyncio.to_thread(prune_tree, copy, frozenset())
        score = await asyncio.to_thread(grade_folder, copy)
        await env.upload(copy / "grades", f"{root}/grades")
    return score
```

- **The agent wrote the copy, so call `prune_tree` before you read it.** A download keeps each
  symlink, and a link that the agent planted (`answer.txt -> /etc/hosts`) reads a file of the
  **host**, under docker too. `prune_tree(copy, frozenset())` removes every link and follows none;
  the second argument is a set of ignore patterns whose matches it removes too. It raises
  `FileExistsError` when a link stays. On Windows under `tempdir`, the download copies the content of a
  directory junction, so `prune_tree` finds no link there.
- **Do not trust what is left.** `prune_tree` keeps every other entry, so read only regular files
  (`Path.is_file()`), and do not build a host path from text that the agent wrote. Do not run the
  agent's code on the host: `ev.workspace.run` runs a command in the environment.
- **Await the work on the copy through `finished`.** A cancel (Ctrl-C) cannot stop the thread that
  copies, so without it the thread can write into the temporary directory while the cleanup removes
  it, and the copy stays on the disk. `finished` runs the work to its end, then raises the cancel; only a
  third Ctrl-C ends the work, so the grader needs its own time limit.
- **The agent can make the download fail.** Under `tempdir`, a FIFO or a directory that the host user
  cannot read does so, and the criterion is an error. Under docker, a FIFO does not, but a directory
  with no read permission that holds a file is an environment error, so the row stays ungraded.
- **A check that writes into the workspace must override `end_of_dialog_only`.** Otherwise a dialog
  that checks its criteria between turns (`check_criteria: every_turn` or `both`) shows the output of
  the check to the agent.
- **What you upload is part of the workspace**, so it stays with the run, under `artifacts/`.

[`tests/third_party/host_folder_grader.py`](https://github.com/UiPath/coder_eval/tree/main/tests/third_party/host_folder_grader.py)
is a complete criterion of this kind, with its own detail, its cost and each kind of result. It
imports only `coder_eval.spi`.

### Run an agent judge

A check can run the built-in [agent judge](TASK_DEFINITION_GUIDE.md#agent_judge) and use its result. The
model derives from `AgentJudgeCriterion`, so it has each field of `agent_judge`:

```python
from typing import Literal

from coder_eval.spi import AgentJudgeCriterion, CriterionResult, Evidence, run_agent_judge


class MyJudgeCriterion(AgentJudgeCriterion):
    type: Literal["my_judge"] = "my_judge"  # pyright: ignore[reportIncompatibleVariableOverride]
    language: str


class MyJudgeChecker:
    async def check(self, criterion: MyJudgeCriterion, ev: Evidence) -> CriterionResult:
        prompt = f"{criterion.prompt}\n\nThe project is in {criterion.language}."
        return await run_agent_judge(criterion.model_copy(update={"prompt": prompt}), ev)
```

- **Derive the model from `AgentJudgeCriterion`, not from `BaseSuccessCriterion`.** That is how `plan`
  knows to resolve the judge's route and to check its agent kind, its tools and its reference. `plan`
  checks the criterion of the task, not what the check changes later. To set a field that the type owns,
  such as `agent`, use a `mode="before"` validator. It reads its own output again from a stored plan, so it
  must accept a value that it set.
- **Await one session before the next.** Join their spend with `sum_usage` and `total_cost`. Each
  transcript has its own file, and the report shows the one that the returned `JudgeDetail` names. A
  session that fails can have none.
- **A session that failed has an `error`.** It starts with `JUDGE_TIMED_OUT` when the session ran out of
  time. Do not catch what `run_agent_judge` raises, also after an earlier session that cost money:
  coder-eval sorts it, as it does for `agent_judge`. The spend of the earlier session is then not booked, and
  the cost of the row still reads as complete. `grade.log` holds the spend of each session that ended.
- **Read exact data through `on_verdict`, not from the returned findings.** A reference line of 20 or more
  characters is removed from the result and the transcript, also inside a longer line, and a common heading
  can be such a line. `run_agent_judge(criterion, ev, on_verdict=verdicts.append)` gives you the
  `JudgeVerdict` before that removal. It is not called when the session gave no valid verdict. Its text can
  hold the reference, so do not copy it into `details` or `PluginDetail`.

[`tests/third_party/retried_judge.py`](https://github.com/UiPath/coder_eval/tree/main/tests/third_party/retried_judge.py)
is a complete criterion of this kind, with two sessions, and
[`checksummed_judge.py`](https://github.com/UiPath/coder_eval/tree/main/tests/third_party/checksummed_judge.py)
is one that reads the verdict. They import only `coder_eval.spi`.

## 3. Workspace steps

A package registers a class with an `apply` method in the `coder_eval.workspace` group:

```toml
[project.entry-points."coder_eval.workspace"]
uipath_plugin_tools = "coder_eval_uipath.steps:PluginToolsStep"
```

A step is duck-typed: any class with this `apply` method, an `spi_version` and a no-argument
constructor is a step. It does not import a protocol from the SPI.

```python
from typing import ClassVar

from coder_eval.spi import Environment, WorkspaceBuild


class MyStep:
    spi_version: ClassVar[int] = 1

    async def apply(self, env: Environment, build: WorkspaceBuild) -> None:
        build.env_overlay["MY_TOOL_HOME"] = f"{build.scratch}/my-tool"
```

The class declares `spi_version`, the SPI it was written against, as a literal, as a harness
class does. The registry refuses a class with no `spi_version`, with another one, or with an
`__init__` that needs an argument, when it loads the group. The builder constructs each
registered class with no arguments, and runs one instance of each after the plugins are staged
and before the task's `pre_run`, in entry-point name order. A step
writes what it learned to the build: `env_overlay` is what the agent and every criterion
command see, and `tool_plugins` is what the record keeps as installed tool versions. A step
cannot set `HOME` or `PATH` on the overlay.

<a id="3-model-pricing"></a>

## 4. Pricing

A package that runs its own models adds USD rates with `register_pricing`. There is no
entry-point group for pricing. Call it at import time, in the module that your entry point
names, so the rates are in place when the registry loads your harness.

```python
from coder_eval.spi import ModelPricing, register_pricing

# Rates per million tokens: input, output, cache write, cache read.
register_pricing({
    "my-model-v1": ModelPricing(3.0, 15.0, 3.75, 0.30),
    "my-free-model": ModelPricing(0.0, 0.0, 0.0, 0.0),
})
```

- **Keys** are usually the bare model id. The lookup tries the model as given, then drops one
  leading `provider/` segment at a time (`azure/gpt-5.6-luna`, then `gpt-5.6-luna`), and strips
  the Bedrock region and `anthropic.` qualifiers from each. The first key with a rate wins, so a
  key registered for `azure/<name>` beats the rate of `<name>`.
- **The same rate again does nothing.** A different rate for a key that already has one raises
  `ValueError`, whether a built-in or another package owns it. The check covers every key
  before any is added.
- **A zero rate is valid.** It prices a free model at `0.0`.

## Test your extension: `coder_eval.testing`

The in-tree suites and a plugin's own tests use the same kit. It does not import `pytest`:
each check raises `AssertionError`, and your suite parametrises it as it likes.

### The decoder: `coder_eval.testing`

| Name | What it checks |
| --- | --- |
| `replay(stream, harness, *, contract=None, requested=None, prompt="go", user_turns=(), ...)` | Replays a recorded `stream.jsonl` through the decoder of the `harness` instance that you give (a `TurnDecoder` with the class attributes `kind` and `contract`, which your harness class has), and returns the `Trajectory`. Give a fresh instance, because the decoder keeps its buffers. The harness version comes from the stream header, and the empty-turn rule from `contract`, the contract the run recorded; with none, from your class's `contract`. The clock follows each line's own time, so a replay measures the intervals that the run measured. It refuses a stream whose header names another kind than `harness.kind`, and an `sdk_message` stream whose SDK is not installed at the recorded version. |
| `harness_line(text, *, src="stdout", stream=None, turn=1, attempt=1)` | One stored line for a decoder test, stamped at `STAMP`. A `follow` line names its `stream`. |
| `FOLLOW_WRITER` | Python source that defines `append(path, text, *, torn=False, pause=0.0)` for the body of a fake CLI: it appends one line to a followed file, and with `torn` it writes the line in two parts. |
| `assert_followed(lines, stream, expected)` | The stored `follow` lines of `stream` are `expected`: each text once, in order. |
| `assert_identities(trajectory)` | The token buckets and the four wall-clock buckets add up. |
| `assert_buckets(trajectory, expected)` | Which token buckets your harness reports on every main-thread step (`"reported"` or `"absent"`). It catches a decoder that stopped reading a bucket. |
| `assert_turn_outcomes(trajectory, expected)` | The trajectory holds these turns, in this order, each ended with the named `Outcome`. |

The kit also gives the kernel and schema names that a decoder test reads: `ReducerError` and
`GRANULARITY_REFUSAL` (what the reducer raises, and the text of its refusal of a usage count),
`parse_stream_line` (one stored line back to its record) and `agent_extension` (the coder_eval
data of an agent step).

```python
from pathlib import Path

from coder_eval.spi import Outcome
from coder_eval.testing import assert_buckets, assert_identities, assert_turn_outcomes, replay
from my_agent.harness import MyHarness


def test_a_recorded_turn_replays_and_closes() -> None:
    trajectory = replay(Path("tests/streams/smoke.jsonl"), MyHarness())
    assert_identities(trajectory)
    assert_buckets(trajectory, {"output": "reported", "cache_creation": "absent"})
    assert_turn_outcomes(trajectory, [Outcome.COMPLETED])
```

### The contract: `coder_eval.testing.conformance`

A conformance case launches your harness against a fake child. The fake is a generated script
that records the argv, the environment, the working directory, the stdin and the config files
that it really received. A case asserts a contract row on that audit, not on what your adapter
believes it built.

| Name | What it does |
| --- | --- |
| `write_fake_cli(directory, name, *, body, version)` | Writes the fake program through `write_program`, which answers `--version` and then runs `body`. |
| `write_program(directory, name, source)` | Writes a Python program that this host runs by its name, and returns its path: a script with a shebang on POSIX, `<name>.exe` on Windows. On Windows the kit needs `distlib` installed. |
| `conformance_environment(root)` | An async context manager that yields a started local `Environment` for the case, so your test builds no driver. |
| `conformance_spec(config, *, workspace_cwd, home=None, **fields)` | The `LaunchSpec` of one case: the prompt `PROMPT`, no route, no plugin, no session. Any keyword sets or overrides a field. |
| `run_conformance(harness, spec, *, env, fake_dir, budgets)` | Runs one turn with the fake first on `PATH`, and returns the audit, the attempt, the stream lines, the trajectory and the `Requested` record that the run asked for. The turn runs under the contract that `contract_for` resolves for `spec`. |
| `read_audit(directory)` | Reads the audit that the fake wrote. |
| `require_audit(result)` | The audit of a run, or an `AssertionError` when the run spawned no child. |
| `STAGED_ROOT` | The path that a case gives as the staged plugin tree. No case writes to it. |
| `assert_replays_to_the_stored_trajectory(result, harness, *, prompt=PROMPT)` | A replay of the run's own lines through a fresh harness, which asks for the run's `requested` under the contract that the run recorded, is the trajectory that the run stored. |
| `enforced_rows(contract)` | One row per `ENFORCED` field, and one per declared permission mode. |
| `assert_every_enforced_row_probed(contract, probes)` | Your probe set covers the enforced rows exactly: none missing, none extra. When `cooperative_stop=True`, it also requires a `STOP_ROW` (`"cooperative_stop"`) probe. |
| `assert_the_turn_stopped(result, *, outcome, tool_calls)` | The attempt ended with `outcome` (an `Outcome` a stop makes, default `Outcome.TOOL_CALL_CAP`) after `tool_calls` calls, with one `stop_requested` line before `attempt_ended`. Your stop probe calls it, then checks that your child received the stop. |
| `ConformanceKit(contract=, run=, harness=, probes=, unstaged=None, recorded_version=, below_range=None, session=None, replays={})` | Your harness's side of the shared scenarios: your turn helper, one probe per enforced row, the version the header must carry, and the turns that must replay to what they stored. Leave a field `None` when your harness cannot observe that scenario. |
| `BelowRange(answer=, minimum=)` | A `--version` answer your probe must refuse, and the minimum the refusal must name. |
| `ReplayCase(outcome=, body=None, limits=None, options={})` | One turn whose live record and replay must be one record, and how it must end. |
| `conformance_scenarios(kit)` | Every shared scenario for `kit`, by name. Parametrize one test over the names. |
| `STOP_EVENTS` | The runner's events, in order, of a turn it stopped at a cap. |

An adapter harness's test also has `AdapterFiles` (the files of a fake adapter),
`credentials_message(launch, spec, pinned)` and `host_turn_request(launch_of, spec, *, fake_dir=None,
turn=1, interrupt_seconds=2.0)` (the first message and the turn request that the host sends), and
`judge_spec(agent, *, workspace_cwd)` (the launch of the agent judge for `agent`).

`harnesses/coder_eval_pi/tests/test_pi_conformance.py` is a complete example.

### Decode cases and stream goldens: `coder_eval.testing.goldens`

| Name | What it does |
| --- | --- |
| `decode_cases(path, decoder)` | The `DecodeCase`s of a YAML file: stored lines in, facts out, and an optional `finish`. A fact that a line after the first said names that line (`line: N`). A line `{"follow": "<stream>", "line": <record>}` is a `follow` line of that stream. |
| `assert_decode_case(case, decoder)` | The lines decode, and `finish` ends, to exactly the facts the case names, or a diff. |
| `assert_stream_golden(stream, harness)` | A recorded stream decodes and replays to `<stream>.expected.json` beside it, and closes both identities. |
| `regenerating()`, `REGENERATE` | `UPDATE_SNAPSHOTS=1` rewrites the expected side of every case and golden. Review the diff as code. |
| `DecodeCase` | One case: `id`, `note`, `src`, `lines`, `finish`, `facts`, `finished`. |

### Recording scrub: `coder_eval.testing.scrub`

A live `stream.jsonl` becomes a committed fixture only through the scrub. It masks every host path,
gives each id a stable stand-in, re-stamps the lines evenly, and then re-reads its own output: a
line, or a Claude content block joined from its streamed fragments, that still names the host
raises `LeakError`. The deltas of another harness's stream are read one line at a time, so a value
that such a stream splits is not seen.

| Name | What it does |
| --- | --- |
| `masked_paths(*roots)` | Every host path and host name that a stored line could carry, mapped to its stand-in. Pass the run's workspace and any other root. |
| `scrub_stream(source, destination, *, paths, secrets=())` | Writes the scrubbed fixture and returns its path. `secrets` are the credential values the run spent, which no pattern can name. |
| `refuse_leaks_in(path, *, secrets=())` | Raises `LeakError` when a committed fixture still carries a host path or one of `secrets`. Run it over every committed recording. |
| `LeakError` | The refusal. Its message masks each value of `secrets`. |
| `STAND_IN_WORKSPACE`, `STAND_IN_TIMESTAMP`, `STAND_IN_EPOCH_MS`, `STAND_IN_SIGNATURE`, `STAND_IN_ID_MARK`, `SECRET_MARK`, `HOST_FILE_TEXT` | The stand-ins that a scrubbed fixture carries. |
| `INIT_KEPT`, `FIXTURE_TOOLS`, `FIXTURE_SKILLS` | The `system/init` fields a fixture keeps, and the synthetic tool and skill lists it carries. |
| `PLATFORM_TEMP` | The platform temp directory, read at import, which `masked_paths` masks. |

A recording stays at the scrub's own fixed point: `scrub_stream` over a committed recording writes
the same bytes. A test that asserts this finds a recording that a newer rule would mask.

### The live check: `coder_eval.testing.bench`

`bench` runs one small probe task per `ENFORCED` contract row against a real model, through the
real pipeline. It reads a verdict per row from the stored grades and trajectory:

- `SUPPORTED`: the probe ran and the row held.
- `UNSUPPORTED`: the contract does not enforce the row, so no probe runs.
- `SKIPPED`: no evidence, for example no credential, a plan refusal or no tool call.
- `DRIFT`: positive evidence that an enforced row did not hold. Only a `DRIFT` is a failure.

```python
import os
from pathlib import Path

from coder_eval.testing.bench import bench


async def test_my_agent_holds_its_contract(tmp_path: Path) -> None:
    report = await bench(
        "my-agent",
        "my-model-v1",
        driver="tempdir",
        run_dir=tmp_path / "bench",
        environ=dict(os.environ),
        host_home=Path.home(),
    )
    print(report.to_markdown())
    assert not report.drift
```

The [run directory](GLOSSARY.md#run-directory) must be new for each call. The built-in harnesses run `bench` from
`tests/live/test_bench_live.py`, in the live CI job of each kind. Each probe spends real tokens, so use the cheapest model of
your vendor. `set_overrides` takes `-D path=value` entries that every probe's plan applies, for example
`("agent.thinking_level=minimal",)` to lower the reasoning effort.

## See also

- The agent guides: [Claude Code](agents/CLAUDE_CODE.md), [Codex](agents/CODEX.md),
  [Antigravity](agents/ANTIGRAVITY.md), [OpenCode](agents/OPENCODE.md), [Pi](agents/PI.md),
  [Grok Build](agents/GROK_BUILD.md) and [Freehand](agents/FREEHAND.md).
  Each built-in harness registers through the same entry-point group.
- [Run-Limit Parity](agents/HARNESS_PARITY.md): the contract of every installed harness.
- [Criteria reference](CRITERIA.md): every criterion type and its fields.
- [Record format](RECORD_FORMAT.md): `trajectory.json`, `execution.json`, `grades.jsonl`
  and `run.json`.
