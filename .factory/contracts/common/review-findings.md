# Review findings in Implement

`review_findings` is packet input only. Report defects in `findings`.
Keep `REV-n` IDs per task across retries, sessions and revisions.
Standalone Code Review IDs are separate.

## Transitions

Route code and test defects through the coordinator to the task's
Implementer, docs to their writer. Request checks separately.

```json
{"findings":[{"id":"REV-1","status":"open","blocking":true,"owner_role":"implementer",
 "summary":"Major: cart.py:7 violates AC-2. The total omits the last item.",
 "evidence":"sum(prices[:-1]) skips it. Sum all prices."}]}
```

Only the assigned author submits `finding_updates`.

```json
{"finding_updates":[{"id":"REV-1","status":"ready",
 "evidence":"cart.py:7 now sums all prices. Verify pending."}]}
```

Set boolean `blocking` on every new finding. On recheck reuse the same task
and ID. An omitted flag inherits its registered value. Never change owner
or blocking status. Judge rechecks `ready` as `fixed` or `open` with evidence.
Only independent review can dismiss or reopen. For misattribution explain
and dismiss the old item with proof. File the defect against the right
owner under a new ID.

## Acceptance

Judge APPROVE and Verifier PASS each require **every** in-scope blocking
ID in `findings` as `fixed` or `dismissed`, including prior closures.
Keep identity fields exact and give fresh evidence after source, file
or graph changes. A writer handoff never clears a blocker. Omission
preserves findings. Integration and archive require current closures.

## Integration findings and failed verification

Split `slice-a:REV-2` into `task_id` and `id`. For a new predecessor
defect use its assigned writer.

```json
{"findings":[{"task_id":"slice-a","id":"REV-2","status":"open","blocking":true,
 "owner_role":"implementer","owner_node_id":"write-a",
 "summary":"Major: export.py:6 violates AC-3. A single record disappears.",
 "evidence":"rows[1:] skips the first row. Export all rows."}]}
```

A failed integration receipt alone cannot authorize predecessor repair.
Follow [correction rules](../../workflow/README.md#correct-a-failed-assignment-or-hand-off-a-blocker).
Diagnose unclear routes. Preserve budgets, history and authority. Reverify
affected dependents and integration. Recheck predecessor blockers against
current source-task file hashes.
