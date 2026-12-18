# Evaluation Run Report

**Run ID**: `2026-02-22_04-18-37`
**Date**: 2026-02-22 04:18:37
**Duration**: 1869.14s
**Model**: `gpt-5.6-terra`

## Summary

- **Total Tasks**: 7
- **Succeeded**: 7
- **Failed**: 0
- **Errors**: 0
- **Pass Rate**: 100.0% (7/7)
- **Avg Reliability Score**: 1.000
- **Avg Generation Latency**: 267.0s
- **Total Assistant Turns**: 7

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| skill-rpa-legacy-create-and-validate | SUCCESS | 1.000 | 229.6s | gpt-5.6-terra | uipath-rpa, windows, legacy, smoke, mode:build, lifecycle:generate, create, validate |
| skill-rpa-uia-google-search | SUCCESS | 1.000 | 435.2s | gpt-5.6-terra | uipath-rpa, windows, smoke, mode:build, lifecycle:generate, uia, xaml |
| skill-rpa-legacy-edit-existing-xaml | SUCCESS | 1.000 | 111.7s | gpt-5.6-terra | uipath-rpa, windows, legacy, smoke, mode:build, lifecycle:generate, edit, validate |
| skill-rpa-legacy-refactor-with-retry-scope-e2e | SUCCESS | 1.000 | 207.9s | gpt-5.6-terra | uipath-rpa, windows, legacy, e2e, mode:build, lifecycle:generate |
| skill-rpa-template-aware-create | SUCCESS | 1.000 | 110.7s | gpt-5.6-terra | uipath-rpa, windows, smoke, mode:build, lifecycle:generate |
| skill-rpa-coded-test-case | SUCCESS | 1.000 | 537.1s | gpt-5.6-terra | uipath-rpa, windows, smoke, mode:build, lifecycle:generate, coded, hooks, test-case |
| skill-rpa-xaml-test-case | SUCCESS | 1.000 | 236.7s | gpt-5.6-terra | uipath-rpa, windows, integration, mode:build, lifecycle:generate, feature:test-case |

## Run-time Notes

> **WARNING:** [skill-rpa-legacy-create-and-validate] expected_turns exceeded: 20/15 (cumulative SDK turns)
> **WARNING:** [skill-rpa-template-aware-create] expected_turns exceeded: 11/4 (cumulative SDK turns)
> **WARNING:** [skill-rpa-coded-test-case] expected_turns exceeded: 28/22 (cumulative SDK turns)


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency |
|---------|---------------|-------|------------|------------------|
| skill-rpa-legacy-create-and-validate | 229.6s | 1 | 1 | 195.4s |
| skill-rpa-uia-google-search | 435.2s | 1 | 1 | 375.2s |
| skill-rpa-legacy-edit-existing-xaml | 111.7s | 1 | 1 | 107.6s |
| skill-rpa-legacy-refactor-with-retry-scope-e2e | 207.9s | 1 | 1 | 203.8s |
| skill-rpa-template-aware-create | 110.7s | 1 | 1 | 106.8s |
| skill-rpa-coded-test-case | 537.1s | 1 | 1 | 531.2s |
| skill-rpa-xaml-test-case | 236.7s | 1 | 1 | 227.3s |


## Token Usage

**Total Tokens**: 7,959,666 (input: 546,592, output: 42,374)
**Cache Tokens**: write: 0, read: 7,370,700
**Total Cost**: $3.0758
**Avg Tokens/Task**: 1,137,095

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| skill-rpa-legacy-create-and-validate | 75,653 | 5,182 | 0 | 720,481 | 801,316 | $0.3576 |
| skill-rpa-uia-google-search | 64,986 | 6,454 | 0 | 1,023,287 | 1,094,727 | $0.4121 |
| skill-rpa-legacy-edit-existing-xaml | 49,967 | 4,275 | 0 | 328,804 | 383,046 | $0.2170 |
| skill-rpa-legacy-refactor-with-retry-scope-e2e | 67,343 | 7,576 | 0 | 916,858 | 991,777 | $0.4090 |
| skill-rpa-template-aware-create | 90,418 | 2,543 | 0 | 425,655 | 518,616 | $0.2965 |
| skill-rpa-coded-test-case | 117,706 | 10,486 | 0 | 2,807,687 | 2,935,879 | $0.9228 |
| skill-rpa-xaml-test-case | 80,519 | 5,858 | 0 | 1,147,928 | 1,234,305 | $0.4609 |


## Command Telemetry

**Total Commands**: 123
**Success Rate**: 109/123 (88.6%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 108 | 87.8% |
| Write | 15 | 12.2% |

### Performance

- **Average Command Time**: 10491.2ms
- **Total Command Time**: 1133.05s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 126318ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |
| Bash | 83352ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |
| Bash | 58450ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |
| Bash | 56270ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |
| Bash | 54548ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |

**Most Common Pattern**: `Bash → Bash → Bash`

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Skill, Bash, Read, Write, Edit, Glob, Grep
- **Model**: gpt-5.6-terra
- **Plugins**: $SKILLS_REPO_PATH

## Environment

- **git_commit**: 12b4660
- **skills_git_commit**: 6b38606
- **cli_version**: 1.203.0-dev.8572
- **tool_plugins**: {'rpa-legacy-tool': '1.203.0-dev.8572', 'rpa-tool': '1.203.0-dev.20260907.12'}
- **coder_eval**: 0.11.7
- **claude_code_cli**: Not Found
- **uv**: uv 0.12.11 (4b53f66b7 2026-02-21 x86_64-pc-windows-msvc)
- **anthropic**: 1.4.0
- **openai**: Not Installed
- **pydantic**: 2.13.5