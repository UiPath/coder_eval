# Evaluation Run Report

**Run ID**: `2026-02-19_04-21-08`
**Date**: 2026-02-19 04:21:09
**Duration**: 2614.69s
**Model**: `gpt-5.6-terra`

## Summary

- **Total Tasks**: 12
- **Succeeded**: 12
- **Failed**: 0
- **Errors**: 0
- **Pass Rate**: 100.0% (12/12)
- **Avg Reliability Score**: 1.000
- **Avg Generation Latency**: 217.9s
- **Total Assistant Turns**: 12

## Task Details

| Task ID | Status | Reliability Score | Latency | Model | Tags |
|---------|--------|-------------------|---------|-------|------|
| skill-rpa-execution-map-greenfield | SUCCESS | 1.000 | 276.1s | gpt-5.6-terra | uipath-rpa, windows, smoke, mode:build, lifecycle:generate |
| skill-rpa-uia-google-search | SUCCESS | 1.000 | 425.9s | gpt-5.6-terra | uipath-rpa, windows, smoke, mode:build, lifecycle:generate, uia, xaml |
| skill-rpa-legacy-edit-existing-xaml | SUCCESS | 1.000 | 154.6s | gpt-5.6-terra | uipath-rpa, windows, legacy, smoke, mode:build, lifecycle:generate, edit, validate |
| skill-rpa-legacy-create-and-validate | SUCCESS | 1.000 | 69.4s | gpt-5.6-terra | uipath-rpa, windows, legacy, smoke, mode:build, lifecycle:generate, create, validate |
| skill-rpa-legacy-refactor-with-retry-scope-e2e | SUCCESS | 1.000 | 206.8s | gpt-5.6-terra | uipath-rpa, windows, legacy, e2e, mode:build, lifecycle:generate |
| skill-rpa-template-aware-create | SUCCESS | 1.000 | 503.3s | gpt-5.6-terra | uipath-rpa, windows, smoke, mode:build, lifecycle:generate |
| skill-rpa-diagnose-missing-scoped-asset | SUCCESS | 1.000 | 69.5s | gpt-5.6-terra | uipath-rpa, windows, integration, mode:diagnose, lifecycle:discover |
| skill-rpa-xaml-test-case | SUCCESS | 1.000 | 180.3s | gpt-5.6-terra | uipath-rpa, windows, integration, mode:build, lifecycle:generate, feature:test-case |
| skill-rpa-fix-broken-xaml-validate-loop | SUCCESS | 1.000 | 103.1s | gpt-5.6-terra | uipath-rpa, windows, integration, mode:diagnose, lifecycle:generate |
| skill-rpa-coded-test-case | SUCCESS | 1.000 | 347.4s | gpt-5.6-terra | uipath-rpa, windows, smoke, mode:build, lifecycle:generate, coded, hooks, test-case |
| skill-rpa-deploy-pack-to-orchestrator | SUCCESS | 1.000 | 236.6s | gpt-5.6-terra | uipath-rpa, windows, integration, mode:operate, lifecycle:generate, outcome-graded |
| skill-rpa-diagnose-faulting-activity-log | SUCCESS | 1.000 | 41.5s | gpt-5.6-terra | uipath-rpa, windows, integration, mode:diagnose, lifecycle:discover |

## Run-time Notes

> **WARNING:** [skill-rpa-execution-map-greenfield] max_turns exhausted
> **WARNING:** [skill-rpa-execution-map-greenfield] expected_turns exceeded: 10/6 (cumulative SDK turns)
> **WARNING:** [skill-rpa-legacy-edit-existing-xaml] expected_turns exceeded: 16/14 (cumulative SDK turns)
> **WARNING:** [skill-rpa-template-aware-create] expected_turns exceeded: 8/4 (cumulative SDK turns)
> **WARNING:** [skill-rpa-coded-test-case] expected_turns exceeded: 24/22 (cumulative SDK turns)


## Generation Metrics

| Task ID | Total Latency | Turns | Asst Turns | Avg Turn Latency |
|---------|---------------|-------|------------|------------------|
| skill-rpa-execution-map-greenfield | 276.1s | 1 | 1 | 253.9s |
| skill-rpa-uia-google-search | 425.9s | 1 | 1 | 362.8s |
| skill-rpa-legacy-edit-existing-xaml | 154.6s | 1 | 1 | 153.5s |
| skill-rpa-legacy-create-and-validate | 69.4s | 1 | 1 | 68.3s |
| skill-rpa-legacy-refactor-with-retry-scope-e2e | 206.8s | 1 | 1 | 205.6s |
| skill-rpa-template-aware-create | 503.3s | 1 | 1 | 500.8s |
| skill-rpa-diagnose-missing-scoped-asset | 69.5s | 1 | 1 | 68.5s |
| skill-rpa-xaml-test-case | 180.3s | 1 | 1 | 176.0s |
| skill-rpa-fix-broken-xaml-validate-loop | 103.1s | 1 | 1 | 101.8s |
| skill-rpa-coded-test-case | 347.4s | 1 | 1 | 344.4s |
| skill-rpa-deploy-pack-to-orchestrator | 236.6s | 1 | 1 | 227.4s |
| skill-rpa-diagnose-faulting-activity-log | 41.5s | 1 | 1 | 40.6s |


## Token Usage

**Total Tokens**: 10,591,868 (input: 756,876, output: 58,220)
**Cache Tokens**: write: 0, read: 9,776,772
**Total Cost**: $4.1677
**Avg Tokens/Task**: 882,655

| Task ID | Input (uncached) | Output | Cache Write | Cache Read | Total | Cost |
|---------|------------------|--------|-------------|------------|-------|------|
| skill-rpa-execution-map-greenfield | 73,706 | 4,954 | 0 | 661,970 | 740,630 | $0.3393 |
| skill-rpa-uia-google-search | 72,465 | 6,666 | 0 | 1,237,899 | 1,317,030 | $0.4725 |
| skill-rpa-legacy-edit-existing-xaml | 54,861 | 5,310 | 0 | 725,128 | 785,299 | $0.3185 |
| skill-rpa-legacy-create-and-validate | 49,663 | 3,292 | 0 | 406,972 | 459,927 | $0.2202 |
| skill-rpa-legacy-refactor-with-retry-scope-e2e | 77,029 | 7,406 | 0 | 1,012,729 | 1,097,164 | $0.4455 |
| skill-rpa-template-aware-create | 57,468 | 1,737 | 0 | 225,908 | 285,113 | $0.1810 |
| skill-rpa-diagnose-missing-scoped-asset | 35,871 | 3,552 | 0 | 285,268 | 324,691 | $0.1714 |
| skill-rpa-xaml-test-case | 60,810 | 4,924 | 0 | 931,057 | 996,791 | $0.3669 |
| skill-rpa-fix-broken-xaml-validate-loop | 55,744 | 4,183 | 0 | 612,114 | 672,041 | $0.2841 |
| skill-rpa-coded-test-case | 91,713 | 8,229 | 0 | 1,914,338 | 2,014,280 | $0.6650 |
| skill-rpa-deploy-pack-to-orchestrator | 88,784 | 5,839 | 0 | 1,584,948 | 1,679,571 | $0.5646 |
| skill-rpa-diagnose-faulting-activity-log | 38,762 | 2,128 | 0 | 178,441 | 219,331 | $0.1387 |


## Command Telemetry

**Total Commands**: 166
**Success Rate**: 151/166 (91.0%)

### Commands by Tool

| Tool | Count | % |
|------|-------|---|
| Bash | 141 | 84.9% |
| Write | 25 | 15.1% |

### Performance

- **Average Command Time**: 7605.8ms
- **Total Command Time**: 1064.81s

### Slowest Commands

| Tool | Duration | Parameters |
|------|----------|------------|
| Bash | 124051ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |
| Bash | 100036ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |
| Bash | 60292ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |
| Bash | 60055ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |
| Bash | 57407ms | {'command': '"C:\\\\Program Files\\\\PowerShell\\\... |

**Most Common Pattern**: `Bash → Bash → Bash`

## Agent Settings

- **Permission Mode**: acceptEdits
- **Allowed Tools**: Skill, Bash, Read, Write, Edit, Glob, Grep
- **Model**: gpt-5.6-terra
- **Plugins**: $SKILLS_REPO_PATH

## Environment

- **git_commit**: 1c8cf02
- **skills_git_commit**: 44d72c5
- **cli_version**: 1.202.0-dev.8414
- **tool_plugins**: {'rpa-legacy-tool': '1.202.0-dev.8414', 'rpa-tool': '1.202.0-dev.20260825.8'}
- **coder_eval**: 0.11.5
- **claude_code_cli**: Not Found
- **uv**: uv 0.12.7 (61291a8ca 2026-02-17 x86_64-pc-windows-msvc)
- **anthropic**: 1.2.0
- **openai**: Not Installed
- **pydantic**: 2.13.5