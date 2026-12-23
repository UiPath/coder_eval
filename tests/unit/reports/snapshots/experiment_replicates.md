## Experiment Report: rep-test

**Variants**: a, b

### Aggregate Metrics

| Metric | a | b | p-value |
|--------|--------|--------|--------|
| Driver | — | — | — |
| Tasks Run | 3 | 3 | — |
| Succeeded | 3 | 1 | — |
| Failed | 0 | 2 | — |
| Errors | 0 | 0 | — |
| Pass Rate | 100.0% | 33.3% | — |
| Pass@3 | 100.0% | 100.0% | — |
| Pass^3 | 100.0% | 0.0% | — |
| Score | 0.900 | 0.650 | — |
| Avg Duration (s) | 3.3 | 3.3 | — |
| Tokens | 1,000 | 1,000 | — |
| Replicates/task | 3 | 3 | — |

### Win Rates

- **a**: 1/1 tasks (100%)
- **b**: 0/1 tasks (0%)

### Per-Task Comparison

| Task | a | b | Best | Spread | Reps |
|------|------|------|------|--------|------|
| task-1 | 0.900 (+) | 0.650 (-) | a | 0.250 | 3 |

### Most Divergent Tasks

- **task-1**: spread=0.250, best=a

### Replicate Statistics

| Variant | Replicates/task | Mean score | 95% CI | Pass-rate (Wilson 95%) |
|---------|-----------------|------------|--------|------------------------|
| a | 3 | 0.900 | [0.850, 0.933] | 3/3 [0.44, 1.00] |
| b | 3 | 0.650 | [0.600, 0.683] | 1/3 [0.06, 0.79] |

### Paired Comparison

*A paired comparison needs at least 2 tasks common to a and b; found 1.*
