# Evaluation Run Report

**Run ID**: `timing-cx-conc`
**Date**: 2026-02-26 08:20:05
**Duration**: 17.20s
**Model**: `gpt-5.4`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 1
- **Failed**: 0
- **Errors**: 0
- **Pass Rate**: 100.0% (1/1)
- **Avg Reliability Score**: 1.000
- **Avg Generation Latency**: 17.2s
- **Total Assistant Turns**: 1

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| timing-concurrent-sleep | SUCCESS | 1.000 | 17.2s | gpt-5.4 | timing-probe |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| timing-concurrent-sleep | 17.2s | 1 | 1 | 15.5s | 2.90s | 7.20s | 5.41s | 21ms |


## Token Usage

**Total Tokens**: 47,457 (input: 26,849, output: 640)
**Cache Tokens**: write: 0, read: 19,968
**Total Cost**: $0.0817
**Avg Tokens/Task**: 47,457

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| timing-concurrent-sleep | 26,849 | 640 | 0 | 19,968 | 47,457 | $0.0817 |


## Command Telemetry

**Total Commands**: 3
**Success Rate**: 3/3 (100.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 3 | 100.0% |

### Performance

- **Average Command Time**: 5354.7ms
- **Total Command Time**: 16.06s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 5407ms | {'command': "/bin/bash -lc 'sleep 3 && echo one > ... |
| Bash | 5395ms | {'command': "/bin/bash -lc 'sleep 3 && echo two > ... |
| Bash | 5262ms | {'command': "/bin/bash -lc 'sleep 3 && echo three ... |

**Most Common Pattern**: `Bash → Bash → Bash`

## Agent Settings

- **Permission Mode**: bypassPermissions
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: gpt-5.4

## Environment

- **git_commit**: 130ff534
- **skills_git_commit**: 8594a09f6
- **cli_version**: 1.201.0
- **tool_plugins**: {}
- **coder_eval**: 0.12.0
- **claude_code_cli**: 2.1.270 (Claude Code)
- **uv**: uv 0.9.9 (Homebrew 2025-11-12)
- **anthropic**: 1.0.0
- **openai**: 2.54.0
- **pydantic**: 2.12.5