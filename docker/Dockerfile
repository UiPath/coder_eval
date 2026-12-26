# coder-eval-agent: the framework image. Node, a Python 3.13 task toolchain, the five vendor CLIs
# (claude, pi, opencode, codex and freehand), grok when built with INSTALL_GROK=1, and nothing of
# coder-eval.
#
# coder-eval does not run inside the container (arch#rule-policy-host-processes): the host drives every command
# through `docker exec`, so there is no entrypoint to pin, no orchestrator to install and no
# version label for the host to assert. The CLI's own version is probed at execute start
# (ADR 0014).
#
# A task Dockerfile that starts `FROM coder-eval-agent:latest` inherits these CLIs and adds
# whatever the task needs. Nothing here may be removed without a contract test failing:
# tests/contract/env/test_docker_image_contract.py asks each CLI for its version.
# uv 0.12.11 and later copy across filesystems about 40 times slower, and an agent's uv copies
# from the image cache into a bind-mounted workspace: time an install on a bind mount before a bump.
ARG UV_VERSION=0.9.9

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM node:22-bookworm-slim

# A task image's `RUN set -o pipefail` needs bash: bookworm's dash refuses it. A task image built
# FROM this one inherits SHELL, and this image's own RUNs run under bash too. Accepted: dash expands the
# `\n` of `echo "a\nb"` and bash does not, and bash reads `echo -e` as a flag
# (ADR 0028#framework-image-runs-run).
SHELL ["/bin/bash", "-c"]

ARG CLAUDE_CODE_VERSION=2.1.346
ARG PI_VERSION=0.87.1
ARG OPENCODE_VERSION=1.19.6
ARG CODEX_CLI_BIN_VERSION=0.156.1
ARG ANTIGRAVITY_SDK_VERSION=0.1.24
ARG CLAUDE_AGENT_SDK_VERSION=0.2.193
ARG OPENAI_CODEX_VERSION=0.156.1
ARG FREEHAND_VERSION=0.1.5
ARG PYTHON_VERSION=3.13.9

# procps is not optional: the environment's liveness probe and its sweep both read `ps`, and the
# grader layer's busybox `ps` cannot see a process the image's own kernel view hides. git is what
# a task's own `pre_run` needs; this python3 (3.11) is the vendor venvs' interpreter. ripgrep is
# what several agents' own base prompts reach for first, and a host shell usually has it, so
# leaving it out scored the same task differently on the two drivers.
# build-essential and curl serve a declared package that compiles and a task or agent that
# fetches. The Delegate SDK's .NET interop needs ICU (ADR 0023#delegate-runs-under-docker).
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python3-venv procps ca-certificates git ripgrep build-essential curl libicu72 \
 && rm -rf /var/lib/apt/lists/*

# The `uv venv` / `uv pip install` fast path: without it PythonEnvStep falls back to
# a pip-seeded `python3 -m venv` (ADR 0028#framework-image-pins-uv).
COPY --from=uv /uv /uvx /usr/local/bin/

# Tasks get Python 3.13, first on PATH with every script pip installs; the
# marker is removed so pip install works as in python:3.13-slim (ADR 0028#framework-image-pins-uv).
ENV UV_PYTHON_INSTALL_DIR=/opt/python
RUN uv python install ${PYTHON_VERSION} \
 && ln -s "$(dirname "$(dirname "$(uv python find ${PYTHON_VERSION})")")" /opt/python/current \
 && rm "$(/opt/python/current/bin/python3 -c 'import sysconfig; print(sysconfig.get_path("stdlib"))')/EXTERNALLY-MANAGED"
ENV PATH=/opt/python/current/bin:$PATH \
    PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore \
    UV_PYTHON_DOWNLOADS=never
# Debian's /etc/profile resets PATH, and Codex runs every command in a login shell.
RUN printf 'export PATH=/opt/python/current/bin:$PATH\n' > /etc/profile.d/task-python.sh

RUN npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} \
      @earendil-works/pi-coding-agent@${PI_VERSION} \
      opencode-ai@${OPENCODE_VERSION}

# OpenCode installs this package into its config directory when it is not there, and a model request
# of the turn waits until that download ends: about 50 s in each new container.
RUN npm install --prefix /root/.config/opencode --save-exact --no-audit --no-fund --cache /tmp/npm \
      @opencode-ai/plugin@${OPENCODE_VERSION} \
 && rm -rf /tmp/npm

# grok (Grok Build) installs only when INSTALL_GROK is not empty, whatever its value (`0` too);
# `make docker-image` gives the arg only for INSTALL_GROK=1. It is opt-in because the binary comes
# from x.ai and not from a registry (ADR 0024#grok-image-opt-in). x.ai
# publishes no checksum, so the SHA-256 of each decompressed binary is pinned here: a changed binary
# fails the build before it is installed or run.
ARG INSTALL_GROK=
ARG GROK_VERSION=1.0.112
ARG GROK_SHA256_X86_64=ceafd11e39f97a608b7ff467bc7830a4f2102ae5ca2465445f032c12e2233145
ARG GROK_SHA256_AARCH64=9c6df4f65f27989298260b52bc206404472b2b878b803cf094115fbac07b9d27
RUN set -euo pipefail; \
    if [ -n "${INSTALL_GROK}" ]; then \
      case "$(uname -m)" in \
        x86_64) arch=x86_64; sum="${GROK_SHA256_X86_64}" ;; \
        aarch64) arch=aarch64; sum="${GROK_SHA256_AARCH64}" ;; \
        *) echo "grok: no pinned binary for $(uname -m)" >&2; exit 1 ;; \
      esac; \
      curl -fsSL "https://x.ai/cli/grok-${GROK_VERSION}-linux-${arch}.gz" -o /tmp/grok.gz; \
      gzip -dc /tmp/grok.gz > /tmp/grok; \
      echo "${sum}  /tmp/grok" | sha256sum -c -; \
      install -m 0755 /tmp/grok /usr/local/bin/grok; \
      rm /tmp/grok.gz /tmp/grok; \
      grok --version; \
    else \
      echo "grok: skipped (INSTALL_GROK is empty)"; \
    fi

RUN /usr/bin/python3 -m venv /opt/codex \
 && /opt/codex/bin/pip install --no-cache-dir openai-codex-cli-bin==${CODEX_CLI_BIN_VERSION} \
 && ln -s /opt/codex/lib/python3*/site-packages/codex_cli_bin/bin/codex /opt/codex/bin/codex \
 && ln -s /opt/codex/bin/codex /usr/local/bin/codex

RUN /usr/bin/python3 -m venv /opt/freehand \
 && /opt/freehand/bin/pip install --no-cache-dir freehand-ai==${FREEHAND_VERSION} \
 && ln -s /opt/freehand/bin/freehand /usr/local/bin/freehand \
 && freehand --version

# Antigravity's harness binary ships inside the `google-antigravity` wheel, whose Linux build
# carries a standalone Go executable. This venv holds only that binary, so `--no-deps` keeps the
# wheel's Python dependencies out of it: the SDK that drives the binary runs from the adapter kit
# below, which drops its own copy of the binary. The path is NOT on PATH: the launch names it
# outright, and it answers no `--version` (arch#antigravity).
RUN /usr/bin/python3 -m venv /opt/antigravity \
 && /opt/antigravity/bin/pip install --no-cache-dir --no-deps \
      google-antigravity==${ANTIGRAVITY_SDK_VERSION} \
 && ln -s /opt/antigravity/lib/python3*/site-packages/google/antigravity/bin/localharness \
      /opt/antigravity/bin/localharness

# The adapter kit (ADR 0021#kit-carries-three-sdks): a relocatable Python and the three vendor SDKs, root-owned
# and not on PATH. The framework image carries each vendor binary already, so the kit drops the
# copies the SDK wheels bundle.
RUN UV_PYTHON_DOWNLOADS=automatic UV_PYTHON_INSTALL_DIR=/opt/coder-eval/python-dist uv python install ${PYTHON_VERSION} \
 && ln -s "$(dirname "$(dirname "$(UV_PYTHON_INSTALL_DIR=/opt/coder-eval/python-dist uv python find ${PYTHON_VERSION})")")" /opt/coder-eval/python \
 && uv pip install --no-cache --python /opt/coder-eval/python/bin/python3 --target /opt/coder-eval/site-packages \
      claude-agent-sdk==${CLAUDE_AGENT_SDK_VERSION} google-antigravity==${ANTIGRAVITY_SDK_VERSION} openai-codex==${OPENAI_CODEX_VERSION} \
 && rm -rf /opt/coder-eval/site-packages/claude_agent_sdk/_bundled /opt/coder-eval/site-packages/codex_cli_bin \
      /opt/coder-eval/site-packages/google/antigravity/bin \
 && /opt/coder-eval/python/bin/python3 -m compileall -q /opt/coder-eval/site-packages

LABEL org.coder-eval.claude-code-version="${CLAUDE_CODE_VERSION}"

WORKDIR /work
