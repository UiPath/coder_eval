# Evaluation Run Report

**Run ID**: `runs012`
**Date**: 2026-12-14 14:16:20
**Duration**: 2.46s
**Model**: `claude-sonnet-4-6`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 1
- **Failed**: 0
- **Errors**: 0
- **Pass Rate**: 100.0% (1/1)
- **Avg Reliability Score**: 1.000
- **Avg End-to-end Latency**: 2.5s
- **Avg Grading**: 0.0s

## Task Details

| Task ID | Status | Reliability Score | Latency (end-to-end) | Agent Wall | Grading | Model | Tags |
|---------|--------|-------------------|----------------------|------------|---------|-------|------|
| agentless_smoke_test | SUCCESS | 1.000 | 2.5s | N/A | 0.0s | claude-sonnet-4-6 | smoke, smoke-pass, agentless |


## Generation Metrics

| Task ID | Total Latency (end-to-end) | Agent Wall | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|----------------------------|------------|-------|------------|------------------|---------|------------|-----------|----------|
| agentless_smoke_test | 2.5s | N/A | 1 | 0 | 0.0s | — | — | — | — |

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: claude-sonnet-4-6

## Environment

- **git_commit**: f36a571c
- **skills_git_commit**: unknown
- **cli_version**: unknown
- **tool_plugins**: {}
- **coder_eval**: 0.12.20
- **claude_code_cli**: Not Found
- **uv**: Not Found
- **anthropic**: 1.17.0
- **openai**: Not Installed
- **pydantic**: 2.14.4