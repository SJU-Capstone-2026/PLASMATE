# Field-level replanning feedback and browser task outcomes

PLASMATE Project Team · December 2026

This record supports Tables 1 and 2 of *Reviewing and Revising Tool-Use Plans with Field-Level Feedback Grounded in User Requests*. The overall completion rate was 39/40 (97.5%). The comparison of feedback methods covered the eight tasks that required replanning.

## Table 1. Final outcomes across 40 browser tasks

| Execution path with field-level feedback | Tasks | Passed | Failed |
| --- | ---: | ---: | ---: |
| No replanning | 32 | 32 | 0 |
| Replanning | 8 | 7 | 1 |
| **All tasks** | **40** | **39** | **1** |

A task passed when its final answer met the task-specific rubric. Plan approval alone was insufficient. Each task contributed one final outcome. The tally uses 39 archived executions and one rerun of task H05 from its saved first plan with a 30,000-token answer input budget. H05 passed without replanning. This accounts for the additional pass relative to the [earlier 38/40 evaluation](https://github.com/SJU-Capstone-2026/PLASMATE/pull/44).

## Table 2. Paired comparison on the eight tasks that required replanning

| Feedback given to the planner | Passed | Failed | Final task completion |
| --- | ---: | ---: | ---: |
| Field-level feedback | 7 | 1 | 7/8 (87.5%) |
| Rejection only | 3 | 5 | 3/8 (37.5%) |

Three tasks passed in both conditions, four passed only with field-level feedback, and one failed in both. One rejection-only execution timed out while generating a revision.

## Evaluation method

Qwen3.5-9B generated plans. Python applied rule-based checks and Perplexity Decider Flash v1.2 reviewed the remaining semantic checks. Each request allowed up to two replans and one answer rewrite. For each of the eight tasks, the rejection-only execution reused the archived first plan, request, and scripted user selections. Both conditions used the same checks and final-answer rubric.

In both conditions the planner received the request and rejected plan. Field-level feedback also identified the disputed input, its current value, the reviewer's finding, and the supporting request text. The rejection-only condition supplied a rejection without those details. H05 was excluded from this comparison because its first plan was approved.

Each task was observed once per condition. Model variation and timeouts can affect the outcomes. The comparison measures the feedback package as a whole. The authors retain the case-level evaluation records.
