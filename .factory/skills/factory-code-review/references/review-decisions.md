# Review routing and evidence

Review intake sends both Choice definitions in one packet after all applicable
mandatory commands succeed. Read the pinned candidate, requirements, policy and
receipts. Apply the [typed Decision contract](../../../contracts/common/decisions.md).

- For `review-product-impact`, name the affected operation, consumer and group,
  and explain what remains after a rollback. Tie changes to tests, instructions
  and rules to the operation or failure they can affect.
- For `review-verification-scope`, name the claim and the evidence needed to
  distinguish its outcomes. Use `direct` for comparing code or observed output
  with a named reference, `trace` for following an event to a consumer's result,
  or `cross-check` when an independent source or calculation is needed. For a
  compound change, keep the additional claims and evidence in the reasoning.

Return original Choice estimates under `answers`, blockers with a reason and
specific missing facts under `unresolved`, and evaluator failures with their
reason and source under `errors`. All three are keyed by Decision ID. If the
impact is unresolved while direct evidence is available, supply the verification
answer and leave the impact open. Distinguish observation from consequence and
keep the actual evaluator identity in `source`. Include the packet's
`route.revision` as `revision` in the submission.
Use the packet's `submission_schema` and `submission_instructions` for the exact
body. Do not add review identity, findings or summary fields. After rejection,
correct the body and resubmit on the same dispatch.

The graph applies the impact floor (minor/low, material/medium, critical/high).
Trace and cross-check require at least medium. The pinned configuration and any
explicit owner request can raise the floor. When a new material fact warrants
reassessment, report its stable ID, criterion, primary evidence and affected
Decision IDs. Re-intake uses the current snapshot and retains the earlier
answers and successful command receipts.

The first Reviewer reads all directions and acceptance requirements. An addressable
question identifies the criterion and expected evidence. For consequential behavior,
state the triggering condition, the consumer and its observable before/after
outcome. Name the original criterion and cite evidence for that specific scenario.
For a cross-check, name the independent source or calculation and explain its
provenance. Use `cross-check` when the expected value in the test comes from the
implementation or assumption being tested. In `independence.source`, cite the
pinned requirement, baseline diff line, or pinned inspection outside the
changed paths that supplies the expected behavior. Explain how that source
determines the expected result in `independence.method`. Cite executed
calculations and candidate observations separately in `evidence`. Review the
derivation and keep the question open when the only expected value uses the
original assumption.

For a claim about a run test, add `test_subject` to the question with `check_id`,
`stage_id` and `test` from the actual test selection. Cite that stage's command
index in the answer. A receipt giving only aggregate counts or a neighboring
test leaves the execution question open for the registered follow-up check.

Targeted reading continues the main Reviewer session. Use the assigned question
and prior confirmed findings with their original IDs. Return an established
answer with evidence or explain what remains open.

The independent Reviewer starts with an isolated session. Build its primary
packet from the pinned requirements, source, command receipts and neutral
question. Transport uses no previous conversation, role memories or coordinator
notes. Keep prior answers and their confidence in the coordinator's state.
Record the independent answer before comparing the two conclusions.
