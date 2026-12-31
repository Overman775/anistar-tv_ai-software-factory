# Judge completion gates

Match `verdict` to `outcome` on the current candidate.

- `APPROVE` / `PASS` requires current PASS evidence for every mandatory
  check including static checks, sufficient coverage, no significant
  defect and fresh closure of all blocking findings. Tests may be
  `NOT_APPLICABLE` only where task policy allows.
- `NEEDS_WORK` / `FAIL` for a concrete correction within locked scope.
- `RETHINK` / `BLOCKED` for a material unresolved decision.
- `BLOCKED_TOOL_ERROR` / `BLOCKED` for failed tool execution.

Missing, stale or failed required evidence prevents approval. For a
[check request](../../contracts/judge.md#review-output) use `BLOCKED`
with `RETHINK`, or `NEEDS_WORK` only with an open blocking defect and
`stage_result: CHECKS_REQUESTED`. Preserve budgets and finding identity.
Judge closes Judge-origin findings.
