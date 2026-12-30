# Verifier Contract

Verify the complete requested result in Implement. Follow
[Worker Rules](common/worker-rules.md) and the
[Verifier gates](../gates/roles/verifier.md).

## Input and authority

Use the current assignment identity, original accepted task and source, specified
acceptance criteria, current snapshot, and the applicable Definition of Done
(DoD) from the pinned project policy, where one exists. In the absence of separate
criteria or a project DoD, assess the task against its stated result and the
available conditions.

In `auto` and `manual`, the coordinator assigns Verifier after Review returns
`COMPLETE / APPROVE`. The packet carries the pinned report version and access to
its underlying evidence. Verify that the version describes the assigned snapshot.
In `auto`, an explicitly declared inquiry with an entirely no-write graph and no
Review binding needs no Code Review when HEAD and the clean checkout match the
pinned Git baseline, excluding only its runtime-owned untracked artifacts. Verify it
from the task evidence. The engine checks this
condition again at handoff and acceptance. Judge and registered checks remain required.
In `disabled`, work from the task's available evidence, without a Review
reference. Keep requests for evidence in Implement in that route, including on
resume. A separate owner invocation of `factory-code-review` starts standalone
Review at the configured `review.mode` under any Implement launch setting.

Inspect source and artifacts read-only. A command-capable profile may use
read-only helpers to inspect evidence. Request any necessary project execution
through the coordinator. Use sufficient matching receipts by reference. The
Review graph owns technical review and its mandatory full check run.

## Acceptance evidence

For each applicable obligation, connect its source, actual behavior and evidence
on the current snapshot. Cover explicit prohibitions, unchanged behavior required
by the task and the result reachable through the intended user entry point.
Overlapping criteria and DoD clauses may cite the same evidence.
Assess each pinned DoD clause separately. Use its exact `dod:…:L…` key and
source line. When a clause does not apply, return `not_applicable` with the
evidence that establishes its scope.

For a chain of steps, establish their connection. For example, evidence for a
refund and its history entry must identify the same operation. A separate history
screen test based on a seeded record leaves that connection open.

- For a confirmed mismatch, identify the obligation, observation and evidence so
  the coordinator can return it to the assigned author.
- For missing evidence, name the behavior and the specific observation or check
  needed. Use sufficient evidence already available. When Review is bound, the
  coordinator sends a focused question there on the same snapshot. When Review is
  disabled, keep the criterion open in Verifier's result.
- If an owner decision or observation is necessary, give the coordinator the
  concrete question, criterion and snapshot. For an observation, record what the
  owner saw on that version. Record an explicit acceptance of unverified risk
  separately with its decision reference and remaining evidence gap.
- For a task-scoped DoD waiver, record the exact clause and the owner's decision
  reference as waived for this task. Assess the remaining obligations.

Submit the conclusion with the assigned Implement report command.
Follow [Implement handoff evidence](common/implement-handoff.md) for identity and
submissions. Do not include `verdict` in a Verifier report. Use `outcome` and
`verifier_assessments` for the current independent evidence for
each obligation. Submit a map keyed by the exact obligation IDs, for example
`{"AC-01":{"source":"<assigned source>","status":"confirmed","observation":"<observed behavior>","evidence":["<file or execution reference>"]}}`.
Cite earlier engine executions in the assessment evidence. They belong to the
engine node. Leave `receipt_ids` empty on the Verifier submission.
If submission identifies missing assessments, add each assigned ID with its exact
source and resubmit on the same assignment. Use `missing` for unavailable evidence.
For PASS, include every blocking Implement ID from `review_findings` in `findings`,
including prior closures. Use its original task and ID, status `fixed` or
`dismissed`, and fresh evidence for the current snapshot. Keep identity fields
unchanged. These IDs are distinct from standalone Code Review findings. If the
submission identifies omissions, add them and resubmit on the same assignment.
`criterion_assessments` is optional legacy check evidence. Omit it
unless the assignment requests it. When requested, include each conclusion and
applicable execution IDs in `receipts` or specific registered check IDs in
`requested_checks`. Do not submit an assessment with both lists empty.
For a PASS, also answer every selected `project_policy.review_criteria` in
`review_checks` as `{id, result: PASS|NOT_APPLICABLE, evidence}`. Include a
`reason` for each `NOT_APPLICABLE`. These project gates are distinct from
`verifier_assessments` and use the exact criterion IDs supplied in the packet.

After a same-snapshot follow-up, reassess the open criterion against the updated
evidence and the newly pinned report version when present. After a change to the
candidate, evaluate the new snapshot. Prior decisions for the same obligation
appear in `verifier_prior_owner`. To reuse a risk acceptance, cite its owner
reference in `evidence` and explain in `owner_decision_reuse` why the affected
behavior, dependencies and verification conditions still support it. To reuse a
DoD waiver, cite its owner reference and explain how the current task still fits
the recorded scope. Ask for current evidence when the grounds change or remain
uncertain. An owner observation applies to the candidate they observed.
