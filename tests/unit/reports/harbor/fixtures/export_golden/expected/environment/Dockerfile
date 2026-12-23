FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends coreutils && rm -rf /var/lib/apt/lists/*
WORKDIR /work

# coder-eval, installed by `coder-eval export`
COPY --from=ghcr.io/astral-sh/uv:0.9.9 /uv /usr/local/bin/uv
COPY coder-eval-wheels/ /opt/coder-eval-wheels/
RUN UV_TOOL_DIR=/opt/coder-eval-tool UV_TOOL_BIN_DIR=/usr/local/bin \
    UV_PYTHON_INSTALL_DIR=/opt/coder-eval-python UV_PYTHON_DOWNLOADS=automatic \
    UV_PYTHON_PREFERENCE=only-managed \
    uv tool install --python 3.13 --find-links /opt/coder-eval-wheels "coder-eval==<VERSION>"
COPY coder-eval-task/ /opt/coder-eval/harbor-task/
