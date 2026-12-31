# Verifier completion gates

Match the task, current snapshot and any bound Review publication.
Derive the whole-task `outcome` from `verifier_assessments` in order.

1. Any `defect` gives `FAIL`, even with open evidence elsewhere.
2. Otherwise any `missing` gives `BLOCKED`.
3. Otherwise `PASS` requires supported conclusions for all obligations,
   each selected project criterion in [review_checks](../../contracts/common/implement-result.md#review)
   and fresh [closure evidence](../../contracts/common/review-findings.md#acceptance)
   in `findings` for every blocking Implement ID.

A passing check proves only the behavior it observes.
