---
name: factory-meta-self-improvement
description: "Review runs and verify a selected factory fix or an authorized series of compatible fixes. Use for manual factory self-improvement."
---

# Factory self-improvement

Coordinate from the permanent controller checkout. Use the installed CLI.
Keep the run ID, owner's question, scope and authority.

## Authorized series

Use completed Retro reports directly. For new analyses request
`--analysis-only` per source. This stops before selection and preserves the
general cursor. It grants no authority to select, change findings or implement.
Normal selection still needs its own independent Judge.

1. Establish authority, sources, scope and acceptance for the series. Compare
   primary evidence. Merge duplicate defects retaining every source and effect.
   Check active children, reservations and prior work. Never silently consume
   findings. Resolve evidence or authority gaps. Separate incompatible bases,
   requirements or scopes.
2. Preserve prior authorized changes on one shared base. Give all compatible
   fixes to one ordinary [Implement](../factory-implement/SKILL.md)
   `single_task`. For **each** defect record a failing check on the base
   and rerun it successfully on the candidate. Its allowed neighbor must pass on both.
3. Keep normal reservations, incident rules, budgets and acceptance. In the
   ordinary pass the engine runs one registered full checker and one independent
   Review covers the entire combined final diff on that version. After edits
   refresh both and any affected evidence. Return one local result. Publication
   and installation require explicit authority.

## Single selecting run

Use `cli self-improvement run` with these operations.

1. `init --request KEY` takes the next batch or a targeted run, file, prior
   Retro report or finding. Set tested repository, writable paths, approved
   commit `--base` and target branch. Scope `--allow-capture` and `--allow-pr`
   independently to actual permission.
2. Follow `status --run RUN`. Use a distinct stable `--request KEY` per
   transition. On lost response reconcile dispatch and observed session before
   retrying with the same key. Report missing sources or workers.
3. `claim` each assignment. On spawn use a fresh session with the ticket's
   model, effort, adapter and instructions. `bind` before `packet`, both with
   `--dispatch ID --handle SESSION`. Deliver only to that worker. Return
   Retro through the graph. Stop here for analysis-only. Selection Judge
   records a preliminary choice before reading the recommendation. Record
   a stopped session before replacement. A fresh Judge chooses independently.

### Selected fix

Use a separate accepted controller when changing its code or pinned
instructions. Set `--repository` to the candidate. In the shared checkout
follow [Implement](../factory-implement/SKILL.md). Supply JSON `action`
through `child --run RUN --request KEY --payload FILE`.

- `prepare` captures approved `files` including local edits, absence and mode.
  Supply `case_check`, `control_check` and `verification` (`command` or
  `behavior`). Compare against these files through Judge, automatic Review
  and delivery, even for restoration to HEAD. Manual Review needs starting
  files matching Git.
- `start` takes `proposal` from `factory.runtime.graph_inputs.propose(repository, graph)`.
  Use only `child.task` as `local_task` in `single_task` with exact scope and
  independent review. Map registered check inputs in `project_check_inputs`
  (empty `{}` if none extra). In `required_checks` cover each AC with a
  task-specific check, excluding registered command IDs. Give every Verify
  `project-checks` resources. Baseline `required_check_ids` includes case,
  control and mandatory companions. Keep one full Verify after all writers and
  Judge after Verify. The parent starts the sole workflow.
- `predict` records active Implementer `dispatch`, `handle` and `expectation`
  after baseline and edit, before testing each changed candidate.
- Bind final Judge to tested files. After acceptance and archive `collect`
  takes receipt IDs `baseline`, `candidate`, `original_control`,
  `candidate_control` for identical checks and inputs.

Retain failed baseline receipts. Send clear defects to their author, unclear
symptoms to BugHunter. For a confirmed baseline defect before any author, use
`workflow revise` only if justified. Retain IDs, tasks, stages, checks and
receipts. Put the author before
the original pair and full Verify in `depends_on`. Add a substantive obligation
such as Judge comparison of both pairs. Reordering alone never suffices.
Confirm invalidation in status before writing. Otherwise keep the blocker.
Never charge baseline failure to later authors. Use engine correction for
existing authors. Stop an active child before parent cancellation releases
its reservation.

### Behavioral checks

Have the assigned operator queue one pinned case using `--queue-only` in
the approved report directory. Request `reserve-trial` with `report_file`, `case_id`,
`attempt_id`, `arm`, `sample`, `criterion`, `token_cap` and shared
`pair_budget`. Combined samples need a distinct `control_criterion`.
Start only after the grant. Settle with `trial-result` and the same
identifiers and report. Match edition to checked files. Keep case, criteria and settings fixed. Count executor and
companion sessions and evaluator use. Stop on absent target failure,
inconclusive environment or insufficient comparison budget. Broader scope
needs an independent example or a return to the supported candidate.

### Delivery

Use `delivery --run RUN --request KEY --payload FILE` with
`{"action":"local"}`. Use `{"action":"publish"}` only when authorized. Preserve local
handoff if blocked. Return outcome, coverage, exact diff, receipts, questions
and next action. Supply [provider measurements](../../workflow/usage.md)
via `--usage-file FILE` for bound native reports when available. Separate
cycle and Implement coverage in `status.usage` from child trial usage.
Report currencies separately.
