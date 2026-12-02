# Review run contract

Run the accepted factory CLI in the reviewed workspace. If the candidate changes
review tooling, use the CLI from an independent accepted installation. Use
`review run` for the Review lifecycle in either caller context. Host adapters
own worker launch, session binding and observation.

## Request

Minimal local request. See [scope and modes](scope-and-modes.md) for optional
`base_sha` and `scope_files`, and for inputs to the other modes.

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
  "command_selection_reason": "Why the selected commands cover this change; name unchecked areas",
  "additional_checks": [],
  "source_evidence": {}
}
```

For PR mode, context.pr is `{url,title,body,captured_at,head_sha}`; title and body
are the actual read text (body may be empty). Sources retain tracker/thread/user
provenance. Empty requirements require an explicit limitation and block intent approval,
not other investigation. Contradictions must be resolved from authorized sources or
retained as limitations and NOT_RUN for affected criteria.

Additional checks: `{id,method,execution:{argv,cwd,timeout_seconds,inputs},after:[]}`.
Inputs are exact paths relative to reviewed workspace; cwd is also workspace-relative.
For a local Review with a non-default project profile, supply `project_profile`
as a workspace-relative path. Review reads that profile from the accepted Git
revision. A manual Review for Implement uses the task's profile, requirements,
policy decisions, and command plan.
Use explicit argv. Project `gates[].checks` at `code-review.complete` select
applicable mandatory checks. The plan keeps declared dependencies and execution
order. Explain an empty applicable set. An additional declaration may strengthen
the input files of an otherwise identical selected policy command. Keep every
registered prerequisite. The run pins inputs across composite stages.

Source evidence: path -> `{content,sha256}` for exact contextual files (unchanged
consumers, implementation search locations). Bytes must match checkout at intake and
remain unchanged. Include command inputs outside diff. Missing source/requirements
must not be converted into invented positive evidence.

`init` prepares schema `"5"`, `snapshot_id`, `scope_hash` and the check plan.
Changes to pinned inputs require a new run. Branch and PR require the pinned
head and clean tracked files. Their supplied patch must match
`git diff --no-ext-diff --no-color BASE...HEAD`. Preserve local work in its
checkout and use a separate checkout when necessary.

## Local lifecycle

The pinned inputs, Decision rounds, attempts, command receipts and QA results
live in `.factory/memory/code-review.sqlite3` in the controlling checkout. A
linked candidate worktree uses its controlling checkout's database. Run lifecycle
commands from the reviewed workspace and use its returned run ID on resume.

| Operation after `review run` | Input and result |
| --- | --- |
| `init` | `--input REQUEST --run NAME` captures a subject. Optional `--depth` sets the owner's minimum. |
| `status` | `--run RUN` shows the ready commands, check results, open reservations, Decision route and direction results. |
| `check` | Supply the declared check ID and stable request. The receipt covers the pinned command and input files. |
| `diagnose-check` | `--run RUN --id CHECK` compares a local Review's failed stage against the accepted base in an isolated copy. A comparable green base records a candidate regression and publishes a new partial report. For the other modes the command records why automated comparison is unavailable. Supply `--evidence CONFIRMED_STOP` only after confirming a lost baseline process has stopped. |
| `reconcile-check` | Use `--run RUN --id CHECK --original-request KEY --request NEW_KEY` to recover the original receipt. If the result is missing, add `--evidence CONFIRMED_STOP` only after confirming the original process and its children stopped. A missing exit result is BLOCKED. |
| `decision-packet` | `--run RUN` returns both Choice definitions, pinned materials and receipts after mandatory checks pass. |
| `decision-submit` | `--run RUN --input DECISIONS --request KEY` records the assessment. |
| `assignment` | `--run RUN --id ASSIGNMENT --request KEY` reserves the assignment shown in status. |
| `bind` | Supply `--run RUN --id ASSIGNMENT --dispatch TICKET --handle HANDLE --request KEY` with the observed session. |
| `packet` | Use `--run RUN --id ASSIGNMENT --dispatch TICKET --handle HANDLE` to read the bound packet. Deliver that packet to the worker with its output contract. |
| `submit` | Supply the same run, assignment, dispatch and handle, plus `--input FILE --request KEY`. The main Reviewer sends the direction results. A follow-up Reviewer sends the [question answer](../../../contracts/reviewer.md#assignment-and-output). |
| `question` | `--run RUN --input FILE --request KEY` names a follow-up criterion and concrete observation. For an executed test, identify the check, physical stage and test in `question.test_subject`. |
| `followup-check` | The bound Tester uses `--run RUN --id ASSIGNMENT --dispatch TICKET --handle HANDLE` to execute the accepted command linked to the question. A repeat reads the same receipt. Use `--evidence CONFIRMED_STOP` only after reconciling the original process. |
| `finish` | `--run RUN --input QA_FILE --request KEY` publishes the [QA result](qa-and-reporting.md) and returns its `report_ref`. |
| `report` | `--run RUN --version VERSION` reads that version's reference, result and Markdown. Omit `--version` to examine the latest publication. A Verifier packet includes the exact command with `--workspace` for reading from another directory. |
| `cancel` | Supply the reason with `--evidence` after reconciling checks and workers. Use `--actor` for the recorded cancellation author when it differs from the coordinator. |
| `history`, `clean` | The completed run retains attempts, observations and results by ID. |

Submit both Decisions against the packet revision. The same evaluator answers
`review-product-impact` and `review-verification-scope` using the supplied
definitions. Use `answers` for grounded Decisions, `unresolved` for missing
facts and `errors` for evaluator failures. A resumed Decision keeps accepted
answers for the same revision. Follow the recorded route and use the IDs in
status for addressed follow-up work.

For a changed candidate in the same task, pass the exact prior reference to
`init` via `--previous-report REFERENCE_JSON`. The main Reviewer packet includes
`previous_findings`. `recheck_diff`, when available, starts at the last completed
reading. A red unread intermediate candidate preserves that earlier reference.
The full baseline comparison remains in `diff` for current evidence locations
and serves as the starting point when no comparable completed reading exists.

Reserve the main Reviewer ticket for `system-design`, `runtime-safety` and
`verification-quality` from the reviewed workspace.

```sh
.factory/tooling/bin/cli review run assignment --run RUN --id reviewer-main --request KEY
```

The main Reviewer submits one object with `reports` containing all three
[direction results](lens-result.md) on that ticket. QA resolves findings and
publishes one structured result. A failed mandatory check can publish an incomplete
result before any Reviewer ticket, with the command receipt and next action.
Distinguish `pipeline_status` from `code_verdict`.

A report reference contains `review_id`, `version`, `snapshot_id` and
`sha256` of the structured result. The positive integer `version` identifies
a publication in one run. It is independent of protocol `schema_version`.
For handoff, use the pinned reference and cite the relevant receipt's check ID,
attempt ID and stage `execution_id`. Published results retain their
`check_receipts` with stage outcomes and log hashes. Implement may send the
pinned reference and exact read command to Verifier. The explicit standalone
caller receives Markdown from that same version.

Reuse a mutation key only for identical input. Reconcile an unknown worker
against its actual host handle before retrying. Capture changed candidate bytes,
scope, requirements or accepted policy as a new review.


Declare optional Tester commands in the accepted project policy at
`code-review.followup`. Each declaration is a read-only filtered test.
A question's `test_subject.followup_check_id` selects one applicable
declaration. Review records its receipt under the question ID in
`followup_check_receipts`. Cite its exact command index in the response.
Successful registration alone supplies no execution evidence.

## Review rule selection and scope

```sh
cli review preview --input review-request.json --json
cli review rules check --path lib/payments/refund.dart
cli review rules check --path lib/payments/refund.dart --show-text project
cli review run prepare-rules --run RUN_ID --json
cli review run explain --run RUN_ID --path lib/payments/refund.dart --side new --json
```

A rule check can report `project · lib/payments/** ·
.factory/project/instructions/payments.md`. It uses the working version of the
project rule map with accepted access filters. Preview uses the graph's selection
and counts without saving a Review or running tests. Explain reads the saved
role, matches and rule text for one candidate side. It makes no OCR calls.

After green receipts, prepare-rules records the selected rule texts and their
links in SQLite. Reviewers load the package from their ticket. `project_policy`
identifies the accepted profile and its hash. Decision receives its selected
`coordinator_rules`. Reviewer and Tester receive their own `worker_rules`.
Review command responses, replay, history and reports expose structured
receipts. Raw process output remains in the command's internal record.
File paths and check IDs remain intact in packets, history and reports.
Source ranges and citations follow Git line positions, using LF as the delimiter.

A publication with a valid rule citation supplies a `rule-text` lookup with the
run, candidate path, side and text hash. A warning can supply the same lookup
when the stored instruction is available for the permitted path.

For a group proposal, use `group-layout` on the main ticket. Read material with
`group-read`, `group-diff`, and `group-search`. Preserve read receipts in
`group-submit` and record open questions with `group-checkpoint`. Use
`review run --help --json` for required flags. Status reports distinct accepted
groups and remains available through Implement review-sync.
