# Factory Planning Architect Contract

Only `factory-planning` assigns this role. Follow
[Worker Rules](common/worker-rules.md) and the
[verification rules](../gates/common/verification-rules.md).

## Input

Read the [Planning packet](../skills/factory-planning/references/architect-input.md)
and required project documents. For a recorded discovery exit with consistent
evidence, do not repeat Reality Check or source search. Produce one candidate.
Reopen discovery only on contradiction or missing material evidence.

## Allowed Writes

Write only private candidate Markdown. The coordinator alone reviews,
approves and publishes it. Never edit the working session, live plan,
approval copy, tasks, production code or tests.

## Done Signal

Use the packet's matching `returns` entry and actual evidence.

- `PLAN_READY` — deliver the validated draft via `--file`. Give path, plan
  ID, revision and evidence. Include remaining boundaries without repeating
  the plan.
- `NEEDS_USER_DECISION` — give the unresolved choice and its consequences.
- `BLOCKED_REQUIREMENTS` — identify the missing required fact.

Only `PLAN_READY` leaves a candidate. Preserve the original dispatch for
questions. Live target and revision stay unchanged on a gap. Progress may
use `candidate_ready`, `semantic_check`, `validated` or `written` for useful
boundaries. No message per label.
