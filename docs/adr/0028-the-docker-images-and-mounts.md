# 0028. The docker images and the framework mounts

## Context

The docker driver runs a replicate in a container of the framework image, a task's own image, or an
image that the framework prepares from one of them. The skills, the adapter and a harness's vendor
directory reach the container as mounts that `docker run` makes, because Docker cannot add a mount
to a running container. The tags and the pins are in arch#values-environments.

## Decision

- <a id="framework-image-pins-uv"></a>**The framework image pins its uv and its task Python, and no
  vendor venv shadows it.** `uv` comes from an exact image stage, never `curl | sh` or a floating
  tag; a run never downloads an interpreter.
- <a id="framework-image-runs-run"></a>**The framework image runs `RUN` under bash.** It sets `SHELL
  ["/bin/bash", "-c"]`, and a task image built `FROM` it inherits that, so a task Dockerfile whose
  `RUN` uses `set -o pipefail` builds on the bookworm base, whose dash refuses it. A task Dockerfile
  that sets its own `SHELL` overrides it.
- <a id="image-declares-its-baked"></a>**An image declares its baked-in versions in one file, read
  before the build.** An image may write a flat JSON object of name to version at
  `/etc/coder-eval/image-versions.json` (`IMAGE_VERSIONS_PATH`). Under container isolation,
  `ImageVersionsStep` reads it first, before any template, `pre_run` or turn, so nothing that runs
  in the environment can change it before the record (`Versions.image_versions`). Under `tempdir`
  the step reads nothing, so no host file is recorded.
- <a id="task-image-has-no-attestation"></a>**A task's Dockerfile image is built with no default
  attestation, so equal build inputs give one image id.** BuildKit's default provenance attestation
  holds the build time, so each build of the same inputs gets a new id, and each replicate prepares
  a new handed-over image. `docker_image.NO_DEFAULT_ATTESTATIONS` turns it off in the build client.
- <a id="uid-runs-handed-over-image"></a>**A uid runs a handed-over image, cached for each (base
  image id, uid), unless its image is a restored commit.** A chown of a full image HOME copies up
  every entry in each fresh container. A pinned base image (an agent judge's, a detached grade's)
  gets the same cache; a restored commit holds the agent's HOME already. A prepare is an
  optimisation, never a gate: on failure the hand-over chowns the whole HOME. The record keeps the
  base image id, so a detached grade's digest check holds. The image holds no credential, because
  the prepare runs before any upload. After a new prepare,
  `docker_image.remove_orphaned_handed_over` removes each handed-over image whose base is gone and
  that this process did not use.
- <a id="one-read-only-skill-tree"></a>**A run has one read-only skill tree for each distinct
  `StagedPlugins`.** A container whose task stages skills mounts it `:ro` from `docker run`; a task
  without skills gets no mount, so a control arm cannot read a treatment arm's skills.
- <a id="adapter-files-read-only"></a>**The adapter files are two read-only mounts.** Under docker
  `coder_eval_adapter` and one plugin's `adapter.py` are mounted `:ro` under
  `/opt/coder-eval/adapter` from `docker run`, never baked into the image or uploaded. The framework
  dir is reserved whole, so no task mount shadows them.
- <a id="vendor-dir-read-only"></a>**A harness's vendor directory is one read-only mount.**
  `Harness.vendor_dir(environ)` names one host directory that the harness runs from. Under docker it
  is mounted `:ro` at `/opt/coder-eval/vendor/<its name>` from `docker run`; a vendor dir that is
  `/` or holds the host HOME is refused, because the agent can read the mount. The local driver
  ignores it, because the host path is already there.

## Alternatives rejected

- **An image-versions path named by an `ENV` variable.** The skills image must write a new flat file
  either way, and a fixed path needs no lookup.
- **A vendor step that reads `$FLOW_SDK_SETUP_STATUS` into `tool_plugins`.** It reads one vendor's
  nested file, and another image's versions would need another step.
- **A trixie base for the framework image.** Its dash accepts `pipefail`, but the move changes the
  vendor venvs' system Python 3.11 and every apt pin.
- **`--provenance=false` in the build argv.** The legacy builder refuses the flag, so the argv needs
  a BuildKit check.
- **A handed-over tag keyed by the image name, not its id.** A rebuilt base then runs a stale HOME.
- **Remove every handed-over image that no container uses.** A replicate between its prepare and its
  `docker run` loses its image.
- **A per-container skill copy, or hard links.** A copy is slower and stays writable; a hard link
  lets the agent write the host file.

## Consequences

- A new framework mount is one read-only entry of `docker_args._mounts`, under `/opt/coder-eval`.
