---
description: >-
  Run each Coder Eval task in its own Floo sandbox — remote isolation with no
  local Docker daemon, using the same task image contract as the docker driver.
---

# Floo Sandbox Isolation

Run each evaluation task inside its own [Floo](https://getfloo.com) sandbox.
This is the remote counterpart of [Docker isolation](DOCKER_ISOLATION.md): the
same staged task contract and in-sandbox entry point, but the worker is a
Floo sandbox instead of a local container, so no Docker daemon is needed on
the host and tasks can run in parallel beyond local capacity.

## One-time setup

```bash
pip install 'coder-eval[floo]'   # the floo-sandbox SDK
export FLOO_API_KEY=...           # your Floo API key
```

Floo offers a 7-day free trial.

The sandbox image must be pullable from a registry by Floo and carry the same
runtime contract as a docker task image: `coder-eval` on `PATH` plus
`/usr/local/bin/coder_eval_entrypoint.sh`. Publish the image you build with
`make docker-image` (or your own task image) to a registry and reference it
by tag. There is no Dockerfile build or local-image path under this driver.

## Running a task on Floo

```yaml
sandbox:
  driver: floo
  floo:
    image: ghcr.io/acme/coder-eval-agent:0.12.19   # required
    # app_name: coder-eval          # Floo app grouping the sandboxes
    # api_key_env: FLOO_API_KEY     # host var holding the Floo API key
    # network: bridge               # bridge | none
    # egress_allowlist:             # outbound domains; empty = unrestricted
    #   - api.anthropic.com
  limits:
    timeout: 1800                   # bounds the entry point; sandbox lifetime adds headroom
    # max_cpus: 2                   # Floo sandbox size
    # max_memory_mb: 4096
```

Environment forwarding reuses the docker allowlist
(`sandbox.docker.env_passthrough` / `env_passthrough_extra`), so a task keeps
one allowlist across drivers. The Floo API key itself is never forwarded into
the sandbox.

## How it works

For each task the host stages `task.yaml` + `context.json` exactly as the
docker driver does, creates one Floo sandbox from `sandbox.floo.image`,
uploads the inputs (plus the task-dir and reference copies when present) with
the sandbox filesystem API, runs the entry point via `Sandbox.exec`, then
downloads the output directory (`task.json` plus artifacts) into the run
directory and terminates the sandbox. Stream events are forwarded to the host
callback, so `--stream` renders as it does for docker.

## Limits versus the docker driver

- No bind mounts: `agent.plugins`, `docker.extra_mounts`, the lean
  `~/.claude` copy, and `docker.working_dir` alignment are not supported
  (plugin tasks are refused at dispatch).
- No `network: llm_only` egress sidecar; use `floo.egress_allowlist` to
  restrict outbound domains, or `network: none` to block outbound entirely.
- Detached grading (`coder-eval evaluate` of an existing run) stays on the
  docker driver.
- `--driver floo` is not wired up yet; select the driver in the task YAML
  (or with `-D sandbox.driver=floo -D sandbox.floo.image=...`).

See the [Floo docs](https://getfloo.com/docs/guides/mcp) for the platform
behind the sandboxes.
