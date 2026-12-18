# Evaluation Run Report

**Run ID**: `timing-cc-orph`
**Date**: 2026-02-26 08:21:39
**Duration**: 10.70s
**Model**: `claude-haiku-4-5-20251001`

## Summary

- **Total Tasks**: 1
- **Succeeded**: 0
- **Failed**: 1
- **Errors**: 0
- **Pass Rate**: 0.0% (0/1)
- **Avg Reliability Score**: 0.000
- **Avg Generation Latency**: 10.7s
- **Total Assistant Turns**: 4

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| timing-orphan-sleep | FAILURE | 0.000 | 10.7s | claude-haiku-4-5-20251001 | timing-probe |


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency | Startup | Generation | Tool exec | Teardown |
|---------|---------------|-------|------------|------------------|---------|------------|-----------|----------|
| timing-orphan-sleep | 10.7s | 1 | 4 | 9.5s | 2.84s | 6.32s | 2ms | 351ms |


## Token Usage

**Total Tokens**: 96,805 (input: 610, output: 555)
**Cache Tokens**: write: 59,714, read: 35,926
**Total Cost**: $0.1264
**Avg Tokens/Task**: 96,805

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| timing-orphan-sleep | 610 | 555 | 59,714 | 35,926 | 96,805 | $0.1264 |


## Command Telemetry

**Total Commands**: 1
**Success Rate**: 0/1 (0.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 1 | 100.0% |

### Performance

- **Average Command Time**: 2.3ms
- **Total Command Time**: 0.00s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 2ms | {'command': 'sleep 300', 'description': 'Sleep for... |

## Agent Settings

- **Permission Mode**: bypassPermissions
- **Allowed Tools**: Bash, Read, Write, Edit, Glob, Grep, Skill
- **Model**: claude-haiku-4-5-20251001
- **Max Turns**: 2
- **Plugins**: (none)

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