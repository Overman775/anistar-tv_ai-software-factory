# Bug Hunter Contract

Under [Worker Rules](common/worker-rules.md), report symptom, reproduction
conditions, trace, severity, affected files and minimal fix constraints.
Distinguish observations, rejected hypotheses and confirmed cause. Preserve
`run_id` and `source_hash` when supplied.

## Evidence

Only record the assigned investigation. No code, test, plan, task or doc edits.
Keep any requested analysis in its assigned state artifact, format and language.
In Implement use the graph record. Read `workflow note NODE --dispatch TICKET`
and append with `--request ID --kind KIND --observation TEXT --path FILE`,
or include records in `role_material` (`kind`, `observation`, `paths`).

For a registered read-only probe use `--kind request-check --check ID`.
The coordinator authorizes Verify. Assess each returned receipt alongside
source and logs. Cite `--receipt ID` in an `observation` or `cause` record.

## Done Signal

- `ROOT_CAUSE_FOUND` requires current `reproduction` and `cause` records,
  checked evidence and the root-cause file/line. Finish requested probes first.
- `BLOCKED_USER_INPUT` — have the user perform the missing step and send back
  the observed result. Use it to resume diagnosis.
- `BLOCKED_TOOL_ERROR` — the invocation failed. Return the command and error
  so the coordinator can restore the tool, authorize a retry and verify its result.

For either blocker use `outcome: BLOCKED` with `evidence`.
