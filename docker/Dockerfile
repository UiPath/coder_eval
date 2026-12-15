# coder-eval-agent: per-task evaluation container.
#
# Built once per coder_eval release (`make docker-image`). The host's
# DockerRunner spawns one container per task; the entrypoint runs the same
# Orchestrator/Sandbox/Agent code as host-process mode and writes task.json
# to a bind-mounted output dir.
#
# Credentials (ANTHROPIC_API_KEY etc.) are NEVER baked in -- the host passes
# them via -e at run time.

FROM python:3.13-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# System deps: git for repo-source templates; curl/ca-certs for HTTPS;
# build-essential because some Python deps (pylint plugins) compile.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        build-essential \
    && rm -rf /var/lib/apt/lists/*

# Node LTS + the Claude Code CLI, pinned. The agent binary is a dominant
# non-model driver of eval results, so it travels with the coder_eval release
# tag and is bumped deliberately -- mirrors the codex CLI pin
# (`openai-codex-cli-bin==…` in pyproject). Leaving it at `@latest` let Docker
# layer caching freeze it nondeterministically across rebuilds.
ARG CLAUDE_CODE_VERSION=2.1.281
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}

# Pi Node CLI, pinned — same rationale as the Claude Code pin above (the agent
# binary is a dominant non-model driver of results; @latest would freeze
# nondeterministically under layer caching). Node 22 + npm are already present.
ARG PI_VERSION=0.87.1
RUN npm install -g @earendil-works/pi-coding-agent@${PI_VERSION}

# Grok Build CLI (xAI's `grok`, a single Rust binary), pinned for the same reason
# as the CLIs above. xAI publishes no checksum, so the SHA-256 of each
# decompressed 1.0.112 binary is pinned here; a re-published artifact fails the
# build instead of changing the agent silently.
# Off by default: the download comes from x.ai, not a registry.
# `make docker-image-grok` (build arg INSTALL_GROK=1) turns it on.
ARG INSTALL_GROK=0
ARG GROK_VERSION=1.0.112
ARG GROK_SHA256_X86_64=ceafd11e39f97a608b7ff467bc7830a4f2102ae5ca2465445f032c12e2233145
ARG GROK_SHA256_AARCH64=9c6df4f65f27989298260b52bc206404472b2b878b803cf094115fbac07b9d27
RUN set -eu; \
    if [ "${INSTALL_GROK}" != "1" ]; then echo "grok: skipped (INSTALL_GROK=${INSTALL_GROK})"; exit 0; fi; \
    case "$(uname -m)" in \
      x86_64) arch=x86_64; sum="${GROK_SHA256_X86_64}" ;; \
      aarch64) arch=aarch64; sum="${GROK_SHA256_AARCH64}" ;; \
      *) echo "unsupported arch $(uname -m)" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://x.ai/cli/grok-${GROK_VERSION}-linux-${arch}.gz" -o /tmp/grok.gz; \
    gzip -dc /tmp/grok.gz > /usr/local/bin/grok; \
    rm /tmp/grok.gz; \
    echo "${sum}  /usr/local/bin/grok" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/grok; \
    grok --version

# uv: matches host sandbox.py's `uv venv` + `uv pip install` fast path.
# Pinned for the same reason as the CLIs above: agents run `uv` themselves
# (coded-agent / function tasks build a venv in the workspace), so its speed is
# part of every such task's wall clock. The workspace is a bind mount and uv's
# cache is not, so uv cannot hardlink and copies every file instead. From 0.12.11
# that cross-filesystem copy is ~40x slower (146-package `uipath-langchain`
# install: 0.3s on 0.12.10, 10-14s on 0.12.11/.12/.19/.21; 60-130s on the CI
# host), and the unpinned install picked it up silently in the 0.12.1 image
# (2026-09-12, uv 0.12.12). Bump deliberately, after timing an install into a
# bind-mounted dir.
ARG UV_VERSION=0.12.10
RUN curl -LsSf https://astral.sh/uv/${UV_VERSION}/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh

WORKDIR /opt/coder_eval

# Install the coder_eval package itself. Build context expects to be the
# repo root; we copy the install-relevant subset to maximize cache hits.
COPY pyproject.toml uv.lock README.md ./
COPY src/ ./src/
# experiments/default.yaml is force-included by hatchling per pyproject.toml.
COPY experiments/default.yaml ./experiments/default.yaml

# Codex, Antigravity, litellm, and harbor are always baked into the image --
# codex/antigravity are peers to the claude-code agent installed above;
# litellm backs the `checker_context.api_route.route: litellm` judge dispatch
# (see pyproject.toml's `litellm` extra), which every DockerRunner-isolated
# task needs available IN-container since the checker runs there too, not
# just on the host; harbor lets this same image double as a Harbor agent
# image (`coder_eval.harbor.agent:CoderEvalAgent`, a
# `harbor.agents.installed.base.BaseInstalledAgent` subclass -- see
# src/coder_eval/harbor/agent.py) without a separate build. `openai-codex`
# (+ its pinned cli-bin), `google-antigravity` (which bundles its
# `localharness` binary as a manylinux wheel), `litellm`, and `harbor` all
# come from public PyPI, so this needs no private-index credentials. The RUN
# below always passes `--extra codex --extra antigravity --extra litellm --extra harbor`.
#
# `pi` IS baked above (pinned PI_VERSION) and its OPENROUTER_API_KEY provider
# credential is in DockerDriverConfig.env_passthrough, so `--driver docker --type pi`
# is supported. `grok` is baked only with INSTALL_GROK=1 (`make docker-image-grok`;
# pinned GROK_VERSION, checksummed): the agent config forwards its agent.api_key_env
# (default XAI_API_KEY) itself, so `--driver docker --type grok-build` works on that image.
# NOT every built-in agent ships here, though: `opencode` is
# registered unconditionally but its CLI is a Node package
# (`npm install -g opencode-ai`), absent from this image -- so `--driver docker`
# does not support it. (OPENROUTER_API_KEY IS now in env_passthrough, added for Pi,
# so an OpenCode env-auth run would authenticate once the CLI is baked; the CLI is
# the remaining blocker.) Adding it means a pinned version that travels with the release
# tag (as CLAUDE_CODE_VERSION / PI_VERSION do) plus an env_passthrough block; see
# docs/agents/OPENCODE.md "Running in Docker".
#
# CODER_EVAL_UV_EXTRAS carries ADDITIONAL opt-in extras on top of those; it
# defaults to none. `make docker-image-full` passes `--extra uipath`, which
# pulls the `uipath` SDK from public PyPI (no credentials required).
ARG CODER_EVAL_UV_EXTRAS=""

# safe-chain min-age exclusions for the codex cli-bin pin (see pyproject [tool.uv]),
# the pinned Antigravity harness, and claude-agent-sdk (its wheel bundles the Claude
# Code CLI). All three are always installed, so the default excludes their pinned
# packages from the min-age gate (each tracks a rapidly-moving harness and may be
# newer than the gate window); callers may override.
ARG SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS="openai-codex-cli-bin,openai-codex,google-antigravity,claude-agent-sdk"

# All extras (codex, antigravity, litellm, and the opt-in uipath) resolve from
# public PyPI per uv.lock, so the build needs no private-index credentials.
RUN export SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS="${SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS}" && \
    uv export --frozen --extra codex --extra antigravity --extra litellm --extra harbor ${CODER_EVAL_UV_EXTRAS} | uv pip install --system -r /dev/stdin

# Sanity check: the in-container entrypoint subcommand must be wired up.
RUN coder-eval _run-task-internal --help > /dev/null

# Stamp the image with the installed coder_eval version so the host can do
# a pre-flight version assertion against `docker image inspect` BEFORE
# spawning the container. Without this the host can only detect drift
# AFTER the (billed) run completes via the version field in task.json.
ARG CODER_EVAL_VERSION=unknown
LABEL org.coder-eval.version="${CODER_EVAL_VERSION}"
# Stamp the pinned agent binary too, so the host can assert it via
# `docker image inspect` before a (billed) run — same rationale as above.
LABEL org.coder-eval.claude-code-version="${CLAUDE_CODE_VERSION}"

WORKDIR /work
# Coder-eval-specific filename so it never collides with a base image's own
# /usr/local/bin/entrypoint.sh. Deliberately NO `ENTRYPOINT` is baked: the host
# pins it at run time via `docker run --entrypoint
# /usr/local/bin/coder_eval_entrypoint.sh`, which makes the in-container
# orchestrator launch robust to whatever a task image's Dockerfile declares.
COPY docker/coder_eval_entrypoint.sh /usr/local/bin/coder_eval_entrypoint.sh
RUN chmod +x /usr/local/bin/coder_eval_entrypoint.sh
