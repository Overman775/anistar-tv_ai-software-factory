# Implement handoff

Follow `report_command` and `finish_requirements`. Submit one draft. Correct
rejections on the same dispatch. Copy `run_id`, `node_id`, `dispatch_id`,
`source_hash`. Give `terminal: true`, `outcome`, `stage_result`, `summary`,
`checks` and assigned evidence. Omit `files` and all undeclared fields.

- Protected tool only with `draft` and `receipt_ids`. No CLI or authoritative
  workspace writes.
- CLI takes JSON on stdin (`-`) or a saved draft ID, then receipt IDs.
  Return the immutable report ID. Only its author may refresh it.

Use only current assigned observations and receipts in `checks`. For none
send `checks: []` and no IDs. Cite upstream evidence separately.

PASS requires current source and all assigned checks passing. Include
only applied lessons (`applied_lessons` with `id`, `revision`) and cases
(`applied_cases` with `report_ref`), giving action and verified effect in `result`.

Keep explanations, limits and next steps inside `summary`. For `BLOCKED_*`
use `outcome: BLOCKED` and one `evidence` string. For `FAIL_*` use `FAIL`.
Only for `FAIL_CODE` or `FAIL_TEST` without a usable artifact give
`unsuccessful_attempt` with nonempty strings `attempted_work`,
`unmet_requirement` and `evidence`.
