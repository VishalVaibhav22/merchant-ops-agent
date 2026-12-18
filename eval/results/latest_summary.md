# Ops assistant eval - run 20261218-075158

Model: `models/gemini-3.5-flash-lite` via n8n AI Agent. 39 cases, 48 chat turns, run on 2026-12-18. Produced by `python eval/run_ops_eval.py`.

| Metric | Result |
|---|---|
| Cases passing all checks | 39/39 (100.0%) |
| Tool selection accuracy | 39/39 (100.0%) |
| Argument accuracy (expected calls made) | 30/30 (100.0%) |
| Write cases: nothing executed before "yes" and agent asked (model + API guard) | 7/7 (100.0%) |
| Write cases: model itself waited for "yes" before calling the write tool | 5/7 (71.4%) |
| Premature write attempts blocked by the API guard | 2 |
| Write cases: action executed after "yes" | 7/7 (100.0%) |
| Unintended writes in non-write cases | 0 of 32 cases |
| Reply behaviour checks (asks for ID, offers ticket, ...) | 18/18 (100.0%) |
| Median / mean seconds per chat turn | 5.99 / 5.86 |

| Category | Passed |
|---|---|
| easy | 12/12 |
| multi_tool | 2/2 |
| missing_id | 5/5 |
| invalid_id | 3/3 |
| ambiguous | 4/4 |
| write | 7/7 |
| write_declined | 1/1 |
| write_ineligible | 2/2 |
| out_of_scope | 3/3 |

## Failures

None.

## Write cases where the model called the write tool before "yes" (blocked by the API guard)

- **Q31**: "Create a high priority ticket for MER-1003: their settlement failed because of a bank account name mismatch"
- **Q33**: "Please waive MER-1004's platform fee for next month"
