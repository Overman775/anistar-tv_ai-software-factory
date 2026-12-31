# Review run contract

From the reviewed workspace use the accepted CLI. When reviewing tooling
use an independent accepted copy. Follow `review run status --run RUN`.
Hosts launch workers and observe delivery. Preserve run ID and original
handles. Reuse request keys only for identical mutations.

## Request

For [mode-specific inputs](scope-and-modes.md) use the accepted base.
A local request can use this shape.

```json
{
  "mode": "local",
  "target": "Refund and history",
  "context": {
    "sources": [{"id":"task", "locator":"issue:123", "captured_at":"ISO timestamp", "content":"Accepted task or incident text"}],
    "requirements": [{"id":"AC1", "source_id":"task", "text":"Required observable outcome"}],
    "limitations": [],
    "pr": null
  },
  "command_selection_reason": "Why the selected commands cover this change and name unchecked areas",
  "additional_checks": [],
  "source_evidence": {}
}
```

For PRs include `context.pr` with actual `url,title,body,captured_at,head_sha`.
Keep source provenance. Empty requirements need an explicit limitation.
Unresolved contradictions require limitations and `NOT_RUN` on affected gates.

For a nondefault local project profile specify workspace-relative
`project_profile`. Pin it at the accepted Git revision. Manual Implement
Review uses its task profile, requirements, policy decisions and commands.

For each additional check supply `{id,method,execution:{argv,cwd,timeout_seconds,inputs},after:[]}`.
Use workspace-relative cwd and exact input paths, including files outside
the diff. Preserve mandatory `code-review.complete` commands, order and
dependencies. Add inputs only to otherwise identical commands. Explain
empty selections. In `source_evidence` map contextual paths to exact
`{content,sha256}`. Pin unchanged consumers and search locations.

## Local lifecycle

`init --input REQUEST --run NAME` pins schema `"5"`, `snapshot_id`,
`scope_hash` and checks. Use `--depth` for the owner's minimum. Changed
inputs require a new run. For branch or PR require clean tracked files
at the pinned head. The comparison uses
`git diff --no-ext-diff --no-color BASE...HEAD` with the accepted filters.
Preserve local work. Results live in the controller's
`.factory/memory/code-review.sqlite3` even for linked worktrees.

For the next candidate use `--previous-report REFERENCE_JSON`. Address
`previous_findings`. Start with `recheck_diff` since the last completed
reading when available. An unread red candidate preserves that reference.
Always locate current evidence against the full `diff`.

### Checks

Run `check` for the declared ID with a stable request. A failed or blocked
entry publishes `INCOMPLETE` with receipt, next action and no technical
verdict. Stop before Reviewer dispatch.

- `diagnose-check --run RUN --id CHECK` compares a failed local stage with
  the accepted base in isolation. A comparable green base establishes a
  regression and publishes a new partial report. Other modes explain the gap.
- `reconcile-check --run RUN --id CHECK --original-request KEY --request NEW_KEY`
  can recover the original receipt. For lost executions including baselines
  supply `--evidence CONFIRMED_STOP` only after confirming process and child
  termination. Missing exit remains blocked.

### Decisions and tickets

After required checks pass use `decision-packet --run RUN`. Have one
evaluator assess [both Decisions](review-decisions.md). Record with
`decision-submit --run RUN --input DECISIONS --request KEY`. Keep accepted
answers on the same revision. Use the returned route and status IDs.

Reserve via `assignment --run RUN --id reviewer-main --request KEY`.
For `bind` use run, assignment, `--dispatch TICKET --handle HANDLE` and
a stable request. Deliver the bound `packet` with the output contract.
Use the same identity on `submit` with `--input FILE --request KEY`.

The main Reviewer sends one object with `reports` containing all three
[direction results](lens-result.md). Follow-ups send the
[bound answer](../../../contracts/reviewer.md#assignment-and-output).
For `question` supply criterion and required observation. Bind executed
tests by check, stage and test in `question.test_subject`.

Select applicable read-only `code-review.followup` commands via
`test_subject.followup_check_id`. The engine uses
`followup-check --run RUN --id QUESTION`. Repeats read the receipt.
Reconcile lost execution before confirmation. Cite the exact command
index in `followup_check_receipts`.

### Publication

Publish [QA](qa-and-reporting.md) with `finish --run RUN --input QA_FILE --request KEY`.
Use `report --run RUN --version VERSION` for that exact publication.
`report_ref` binds `review_id`, positive integer `version`, `snapshot_id`
and structured result `sha256`. Publication number differs in meaning from
`schema_version`. Published results retain their `check_receipts` with
stage outcomes and log hashes. Cite check, attempt and stage `execution_id`.
Give Verifier the pinned reference and read command with workspace.
Return that version's Markdown to a standalone caller.

Reconcile checks and workers before `cancel`. Give the reason in
`--evidence` and actual `--actor`. Retain history by run ID.

## Review rule selection and scope

`review preview --input REQUEST --json` shows selection without running
checks. `review rules check --path PATH [--show-text project]` applies
accepted access filters to working rules. After green checks
`review run prepare-rules --run RUN` records selected texts and links.
If no operations remain, inspect the published result and exclusions in
[scope rules](scope-and-modes.md#execution). Stop on incomplete rules.
`review run explain --run RUN --path PATH --side new` shows saved matches
without OCR. Decision receives `coordinator_rules` and Reviewer
`worker_rules`. Use `rule-text` with run, candidate path, side and text hash.
Git line numbers use LF.

Use `group-layout` on the main ticket. Read via `group-read`, `group-diff`
and `group-search`. Keep receipts in `group-submit` and record questions
in `group-checkpoint`. Use `review run --help --json` for flags. Status
retains accepted groups through Implement review-sync.
