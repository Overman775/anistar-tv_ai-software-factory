# Review routing and evidence

After all applicable mandatory commands pass, assess both
[Decisions](../../../contracts/common/decisions.md) from the pinned subject,
requirements, policy and receipts.

- `review-product-impact` — affected operation, consumer, group and what
  persists after rollback. Include how test, rule or instruction changes
  affect actual outcomes.
- `review-verification-scope` — claim and distinguishing evidence. Use
  `direct` for comparison with a known reference, `trace` for following
  effects to a consumer or `cross-check` for an independent expectation.
  Keep additional claims in the reasoning.

Use `submission_schema` with `revision` from `route.revision`. Key
`answers`, `unresolved` and `errors` by Decision ID. Give grounded estimates,
specific missing facts or evaluator failures respectively, with actual
evaluator `source`. Answer each independently. Correct rejected bodies on
the same dispatch. Keep findings out.

The graph maps impact to minimum depth (minor/low, material/medium,
critical/high). Trace and cross-check need at least medium. Configuration
and explicit requests can raise it. For a new material fact give stable
ID, criterion, primary evidence and affected Decisions. Re-intake on the
current snapshot preserves earlier answers and passing receipts.

## Evidence questions

Identify criterion, trigger, consumer, before/after outcome and evidence
needed. If a test derives expectations from the candidate or disputed
assumption, require `cross-check`. Cite the pinned requirement, baseline
line or unchanged inspection in `independence.source`. Derive the result
in `independence.method`. Cite calculations and observations separately
in `evidence`. Leave circular reasoning open.

For executed tests bind `test_subject` to actual `check_id`, `stage_id`
and `test`. Cite that stage's command index. Aggregate counts or neighboring
tests leave the question open for a registered follow-up.

Continue targeted reading with the main Reviewer and prior findings and
IDs. Independent sessions receive pinned sources, requirements, receipts
and neutral question only. Record the independent answer before comparing
prior conclusions. Never leak prior answers, memory or coordinator notes.
