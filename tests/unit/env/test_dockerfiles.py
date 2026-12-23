"""The two image contracts, read as text.

No case pins an entrypoint or a version label: there is no entrypoint and no coder-eval in
either image (arch#docker).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coder_eval.reports.harbor.paths import UV_IMAGE
from coder_eval.schema.inputs.container_paths import (
    CONTAINER_FRAMEWORK_DIR,
    CONTAINER_KIT_PYTHON,
    CONTAINER_KIT_SITE_PACKAGES,
)


DOCKER = Path(__file__).resolve().parents[3] / "docker"
FRAMEWORK = DOCKER / "Dockerfile"
RUNTIME = DOCKER / "Dockerfile.runtime"
MAKEFILE = DOCKER.parent / "Makefile"

KIT_DIR = CONTAINER_FRAMEWORK_DIR
KIT_NODE_BIN = f"{KIT_DIR}/node/bin"

BUNDLED_BINARIES = (
    f"{CONTAINER_KIT_SITE_PACKAGES}/claude_agent_sdk/_bundled",
    f"{CONTAINER_KIT_SITE_PACKAGES}/codex_cli_bin",
    f"{CONTAINER_KIT_SITE_PACKAGES}/google/antigravity/bin",
)
"""The vendor binaries the SDK wheels bundle; the framework image carries each one already."""


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def dockerfile_arg(text: str, name: str) -> str | None:
    """The value of the file's `ARG <name>=<value>` line, or None when it declares no default."""
    match = re.search(rf"^ARG {name}=(\S+)", text, re.MULTILINE)
    return match.group(1) if match else None


def _apt_packages(text: str) -> set[str]:
    """The package names of the file's one `apt-get install` command, without its comments."""
    match = re.search(r"apt-get install -y --no-install-recommends \\\n(.*?)&&", text, re.DOTALL)
    assert match is not None, "no apt-get install command"
    return set(match.group(1).replace("\\", " ").split())


def kit_run(text: str) -> str:
    """The one ``RUN`` that builds the adapter kit, its continuation lines joined."""
    instructions = re.sub(r"\\\n\s*", " ", text).splitlines()
    target = f"--target {CONTAINER_KIT_SITE_PACKAGES}"
    runs = [line for line in instructions if line.startswith("RUN ") and target in line]
    assert len(runs) == 1, f"{len(runs)} kit RUN instructions"
    return runs[0]


def grok_run(text: str) -> str:
    """The one ``RUN`` that installs grok, its continuation lines joined."""
    instructions = re.sub(r"\\\n\s*", " ", text).splitlines()
    runs = [line for line in instructions if line.startswith("RUN ") and "x.ai/cli/grok-" in line]
    assert len(runs) == 1, f"{len(runs)} grok RUN instructions"
    return runs[0]


def kit_sdk_pins() -> dict[str, tuple[str, str]]:
    """Each kit SDK's ``ARG`` name, mapped to its distribution and the pin its plugin drives."""
    from coder_eval_antigravity import contract as antigravity
    from coder_eval_claude import launch as claude
    from coder_eval_codex import contract as codex

    return {
        "CLAUDE_AGENT_SDK_VERSION": (claude.SDK_PACKAGE, claude.PINNED_SDK_VERSION),
        "ANTIGRAVITY_SDK_VERSION": (antigravity.SDK_PACKAGE, antigravity.PINNED_SDK_VERSION),
        "OPENAI_CODEX_VERSION": (codex.SDK_PACKAGE, codex.PINNED_SDK_VERSION),
    }


@pytest.mark.parametrize("path", [FRAMEWORK, RUNTIME], ids=["framework", "runtime-kit"])
def test_both_files_exist(path: Path) -> None:
    assert path.is_file()


@pytest.mark.parametrize(
    "name",
    [
        "CLAUDE_CODE_VERSION",
        "PI_VERSION",
        "OPENCODE_VERSION",
        "CODEX_CLI_BIN_VERSION",
        "UV_VERSION",
        "PYTHON_VERSION",
        "ANTIGRAVITY_SDK_VERSION",
        "CLAUDE_AGENT_SDK_VERSION",
        "OPENAI_CODEX_VERSION",
    ],
    ids=["claude", "pi", "opencode", "codex", "uv", "python", "antigravity-sdk", "claude-sdk", "codex-sdk"],
)
def test_a_cli_pin_is_the_same_in_both_images(name: str) -> None:
    """A task that overlays the kit must get the CLI and the SDK the framework image would have given it."""
    framework, runtime = dockerfile_arg(_text(FRAMEWORK), name), dockerfile_arg(_text(RUNTIME), name)
    assert framework is not None, f"{name} is not pinned in the framework image"
    assert runtime is not None, f"{name} is not pinned in the runtime kit"
    assert framework == runtime


@pytest.mark.parametrize("path", [FRAMEWORK, RUNTIME], ids=["framework", "runtime-kit"])
def test_a_file_that_declares_a_pin_twice_declares_one_value(path: Path) -> None:
    """The runtime kit re-declares ``CLAUDE_CODE_VERSION`` for its label; a bump of one line alone
    would label the kit with a CLI it does not carry, and `dockerfile_arg` reads the first only."""
    declared: dict[str, set[str]] = {}
    for name, value in re.findall(r"^ARG (\w+)=(\S+)", _text(path), re.MULTILINE):
        declared.setdefault(name, set()).add(value)
    assert {name: values for name, values in declared.items() if len(values) > 1} == {}


def test_every_cli_pin_is_an_exact_version() -> None:
    """A floating tag would make two builds of the same commit run different agents."""
    text = _text(FRAMEWORK)
    names = (
        "CLAUDE_CODE_VERSION",
        "PI_VERSION",
        "OPENCODE_VERSION",
        "CODEX_CLI_BIN_VERSION",
        "FREEHAND_VERSION",
        "UV_VERSION",
        "PYTHON_VERSION",
    )
    for name in names:
        pinned = dockerfile_arg(text, name)
        assert pinned is not None, f"{name} is not pinned"
        assert re.fullmatch(r"\d+\.\d+\.\d+", pinned), f"{name}={pinned!r} is not an exact version"


def test_uv_is_copied_from_its_pinned_image() -> None:
    """`PythonEnvStep` tries `uv venv` first; without it every venv is a pip-seeded 24 MB tree."""
    text = _text(FRAMEWORK)
    assert "FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv" in text
    assert "COPY --from=uv /uv /uvx /usr/local/bin/" in text
    assert "astral.sh/uv/install.sh" not in text


def test_the_image_uv_is_the_export_uv() -> None:
    """The Harbor export copies `uv` from `UV_IMAGE`; a bump of one pin alone fails here."""
    assert f"ghcr.io/astral-sh/uv:{dockerfile_arg(_text(FRAMEWORK), 'UV_VERSION')}" == UV_IMAGE


def test_the_framework_image_carries_the_antigravity_release_the_plugin_drives() -> None:
    """The host SDK and the container binary speak one wire; a drifted pin fails at the handshake.

    The runtime kit does not carry it: it exists for a task's own base image, and the binary is a
    100 MB payload that only `driver: docker` on the framework image needs (arch#antigravity).
    """
    from coder_eval_antigravity.contract import PINNED_SDK_VERSION

    assert dockerfile_arg(_text(FRAMEWORK), "ANTIGRAVITY_SDK_VERSION") == PINNED_SDK_VERSION


def test_the_framework_image_carries_the_codex_binary_the_plugin_drives() -> None:
    """`preflight` refuses a binary outside the contract's range, so a drifted image pin fails every
    docker Codex run with `HarnessVersionError` (arch#codex)."""
    from coder_eval_codex.contract import PINNED_SDK_VERSION

    assert dockerfile_arg(_text(FRAMEWORK), "CODEX_CLI_BIN_VERSION") == PINNED_SDK_VERSION


def test_the_framework_image_opencode_resumes_a_long_retry() -> None:
    """OpenCode 1.18.30 never sends a retry whose waits pass about 9 s, so one vendor error in a
    turn ends as a stall."""
    pinned = dockerfile_arg(_text(FRAMEWORK), "OPENCODE_VERSION")
    assert pinned is not None
    assert tuple(int(part) for part in pinned.split(".")) >= (1, 19, 6)


def test_the_framework_image_carries_the_cli_the_pinned_sdk_bundles() -> None:
    """Under docker the plugin runs the image's `claude`, not the SDK's bundled one. Each SDK release
    is built against its bundled CLI (the initialize request, the user-message flags), and that CLI
    computes the cost the record keeps."""
    from claude_agent_sdk._cli_version import __cli_version__

    assert dockerfile_arg(_text(FRAMEWORK), "CLAUDE_CODE_VERSION") == __cli_version__


def test_the_framework_image_installs_grok_only_on_request_and_checks_it_first() -> None:
    """The grok binary comes from x.ai and not from a registry, and x.ai publishes no checksum. So a
    changed binary must fail the build before it is installed or run (ADR 0024#grok-image-opt-in)."""
    from coder_eval_grok.contract import MINIMUM_CLI_VERSION

    text = _text(FRAMEWORK)
    run = grok_run(text)
    assert re.search(r"^ARG INSTALL_GROK=$", text, re.MULTILINE), "grok is not off by default"
    assert '[ -n "${INSTALL_GROK}" ]' in run
    version = dockerfile_arg(text, "GROK_VERSION")
    assert version is not None
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"GROK_VERSION={version!r} is not an exact version"
    assert tuple(map(int, version.split("."))) >= tuple(map(int, MINIMUM_CLI_VERSION.split(".")))
    for name in ("GROK_SHA256_X86_64", "GROK_SHA256_AARCH64"):
        pinned = dockerfile_arg(text, name)
        assert pinned is not None, f"{name} is not pinned"
        assert re.fullmatch(r"[0-9a-f]{64}", pinned), f"{name} is not a SHA-256 value"
        assert f"${{{name}}}" in run, f"{name} is not checked"
    assert "sha256sum -c" in run, "the download is not checked"
    check = run.index("sha256sum -c")
    assert check < run.index("/usr/local/bin/grok"), "grok is installed before the check"
    assert check < run.index("grok --version"), "grok runs before the check"


def test_make_passes_install_grok_only_for_the_value_one() -> None:
    """The Dockerfile installs grok for any value that is not empty, so ``INSTALL_GROK=0`` must
    reach it as no build arg."""
    lines = _text(MAKEFILE).splitlines()
    assert "INSTALL_GROK ?=" in lines
    recipe = lines[next(n for n, line in enumerate(lines) if line.startswith("docker-image:")) + 1]
    assert "$(if $(filter 1,$(INSTALL_GROK)),--build-arg INSTALL_GROK=1)" in recipe
    assert recipe.count("INSTALL_GROK") == 2, recipe


def test_the_framework_image_links_the_antigravity_binary_where_the_launch_names_it() -> None:
    from coder_eval_antigravity.contract import BINARY_IN_IMAGE

    assert BINARY_IN_IMAGE in _text(FRAMEWORK)


@pytest.mark.parametrize("cli", ["codex", "freehand"])
def test_the_framework_image_puts_the_venv_cli_on_the_path(cli: str) -> None:
    """codex and freehand each live in their own venv, and a link, not a `PATH` entry, keeps that
    venv's `python3` and `pip` from shadowing the task's."""
    text = _text(FRAMEWORK)
    assert f"ln -s /opt/{cli}/bin/{cli} /usr/local/bin/{cli}" in text
    assert not re.search(rf"^ENV PATH=/opt/{cli}/bin", text, re.MULTILINE)


def test_the_framework_image_carries_the_freehand_release_the_plugin_reads() -> None:
    """The image pin is the oldest CLI the decoder reads, so a docker Freehand run probes a version
    inside the contract's range (ADR 0025#freehand-docker-recommended)."""
    from coder_eval_freehand.contract import MINIMUM_CLI_VERSION

    text = _text(FRAMEWORK)
    assert "/opt/freehand/bin/pip install --no-cache-dir freehand-ai==${FREEHAND_VERSION}" in text
    assert dockerfile_arg(text, "FREEHAND_VERSION") == MINIMUM_CLI_VERSION


def test_the_task_toolchain_is_declared() -> None:
    """Tasks get Python 3.13, pip and compilers; the vendor venvs keep 3.11."""
    text = _text(FRAMEWORK)
    assert {"build-essential", "curl"} <= _apt_packages(text)
    install = "uv python install ${PYTHON_VERSION}"
    for line in (install, "/opt/python/current", "EXTERNALLY-MANAGED", "PATH=/opt/python/current/bin:$PATH"):
        assert line in text, line
    for venv in ("/opt/codex", "/opt/antigravity", "/opt/freehand"):
        assert f"/usr/bin/python3 -m venv {venv}" in text, venv
    assert text.index("UV_PYTHON_DOWNLOADS=never") > text.index(install)


def test_the_framework_image_runs_its_build_under_bash() -> None:
    """Bookworm's dash refuses `set -o pipefail`; a task image built `FROM` this one inherits `SHELL`."""
    lines = _text(FRAMEWORK).splitlines()
    final = max(n for n, line in enumerate(lines) if line.startswith("FROM "))
    first = next(line for line in lines[final + 1 :] if line.strip() and not line.startswith("#"))
    assert first == 'SHELL ["/bin/bash", "-c"]'


def test_a_login_shell_keeps_the_task_python_first() -> None:
    """Debian's `/etc/profile` resets `PATH`, and Codex runs every command in a login shell."""
    text = _text(FRAMEWORK)
    assert "export PATH=/opt/python/current/bin:$PATH" in text
    assert "> /etc/profile.d/task-python.sh" in text


def test_the_framework_image_installs_what_the_environment_reads() -> None:
    """`ps` is the liveness probe and the sweep; git and python3 are what a task's own steps need;
    libicu72 is what the Delegate SDK's .NET interop needs."""
    assert {"procps", "git", "python3", "libicu72"} <= _apt_packages(_text(FRAMEWORK))


def test_the_framework_image_works_in_the_bind_mount_target() -> None:
    assert re.search(r"^WORKDIR /work", _text(FRAMEWORK), re.MULTILINE)


@pytest.mark.parametrize("path", [FRAMEWORK, RUNTIME], ids=["framework", "runtime-kit"])
def test_the_adapter_kit_carries_each_sdk_at_its_plugin_pin(path: Path) -> None:
    """An adapter refuses a session whose SDK differs from the plugin's pin."""
    text = _text(path)
    pins = kit_sdk_pins()
    assert {name: dockerfile_arg(text, name) for name in pins} == {name: pin for name, (_, pin) in pins.items()}
    for name, (distribution, _) in pins.items():
        assert f"{distribution}==${{{name}}}" in kit_run(text), name


@pytest.mark.parametrize("path", [FRAMEWORK, RUNTIME], ids=["framework", "runtime-kit"])
def test_the_adapter_kit_drops_the_binaries_the_sdk_wheels_bundle(path: Path) -> None:
    """The framework image carries each vendor binary already; the copies would add 647 MiB."""
    removed = re.search(r"&& rm -rf (.*?) &&", kit_run(_text(path)))
    assert removed is not None, "the kit RUN removes nothing"
    assert set(BUNDLED_BINARIES) <= set(removed.group(1).split())


def test_one_run_builds_the_adapter_kit_in_both_images() -> None:
    """The kit interpreter is the task Python's pin, and a kit fix made in one file reaches both."""
    framework = kit_run(_text(FRAMEWORK))
    assert framework == kit_run(_text(RUNTIME))
    assert "uv python install ${PYTHON_VERSION}" in framework
    assert f"--python {CONTAINER_KIT_PYTHON}" in framework


@pytest.mark.parametrize("path", [FRAMEWORK, RUNTIME], ids=["framework", "runtime-kit"])
def test_the_adapter_kit_is_not_on_any_path(path: Path) -> None:
    """The kit Python is coder-eval's own; the task's ``python3`` and ``pip`` never resolve into it."""
    assert not re.search(rf"PATH=\S*{re.escape(KIT_DIR)}/(python|site-packages)", _text(path))


def test_the_kit_installs_under_the_one_fixed_path() -> None:
    """A task overlays the kit with one `COPY --from`, so everything must live under that path."""
    text = _text(RUNTIME)
    assert KIT_NODE_BIN in text
    assert f"COPY --from=builder {KIT_DIR} {KIT_DIR}" in text
    assert "/opt/codex" not in text, "the kit's codex must live under the kit path, not the image's"


def test_the_kit_puts_itself_on_an_interactive_path() -> None:
    assert "/etc/profile.d/coder-eval.sh" in _text(RUNTIME)


@pytest.mark.parametrize("path", [FRAMEWORK, RUNTIME], ids=["framework", "runtime-kit"])
def test_neither_image_carries_coder_eval(path: Path) -> None:
    """arch#environment-protocol: the framework runs on the host and reaches in through `docker exec`."""
    text = _text(path)
    assert "_run-task-internal" not in text
    assert "coder_eval_entrypoint" not in text
    without_kit_paths = re.sub(rf"{re.escape(KIT_DIR)}/\S*", "", text)
    assert not re.search(r"pip install.*\bcoder.eval\b", without_kit_paths)
    assert "ENTRYPOINT" not in text


@pytest.mark.parametrize("path", [FRAMEWORK, RUNTIME], ids=["framework", "runtime-kit"])
def test_neither_image_stamps_a_version_label_the_host_asserts(path: Path) -> None:
    """The old host refused an image without `org.coder-eval.version`; nothing asserts it now."""
    assert "org.coder-eval.version" not in _text(path)


def test_the_kit_verifies_the_node_tarball_it_downloads() -> None:
    """A piped `curl | tar` would mask a 404 and admit a tampered Node from a compromised CDN."""
    text = _text(RUNTIME)
    assert "SHASUMS256.txt" in text
    assert "sha256sum -c -" in text
