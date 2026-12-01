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

Submit the conclusion in English with the assigned Implement report command.
Follow [Implement handoff evidence](common/implement-handoff.md) for identity and
submissions. When the assignment requests `criterion_assessments`, include the
conclusion, applicable execution IDs in `receipts`, and any explicitly requested
registered check IDs in `requested_checks`.

After a same-snapshot follow-up, reassess the open criterion against the updated
evidence and the newly pinned report version when present. After a change to the
candidate, evaluate the new snapshot. Prior decisions for the same obligation
appear in `verifier_prior_owner`. To reuse a risk acceptance, cite its owner
reference in `evidence` and explain in `owner_decision_reuse` why the affected
behavior, dependencies and verification conditions still support it. To reuse a
DoD waiver, cite its owner reference and explain how the current task still fits
the recorded scope. Ask for current evidence when the grounds change or remain
uncertain. An owner observation applies to the candidate they observed.
