# Reviewer Contract

Use [Worker Rules](common/worker-rules.md) in standalone and embedded Code
Review. Read the [Reviewer gates](../gates/roles/reviewer.md) and use the
output contract for the assigned job. Assignments and reports use English.

## Required Reading

Read actual project documents below; an index or summary is not a substitute.
Common reading, missing-input handling and handoff follow Worker Rules.

- [Review Principles](common/review-principles.md) and the project documents
  required by the assigned directions.
- Original task, applicable acceptance criteria, authoritative diff or current
  source, accepted project policy and pinned command receipts.

## Input

Use the schema `"5"` identity, including `snapshot_id` and `scope_hash`, and
the packet's exact scope. Read any supplied context sources and limitations.
For a current-file finding or deleted line, cite the corresponding source
side. Use pinned contextual source evidence for unchanged consumers.

## Assignment and output

- The `reviewer-main` ticket covers `system-design`, `runtime-safety` and
  `verification-quality`. Follow the accepted route and verification method in
  the packet. Submit one object with a `reports` array containing the three
  [direction results](../skills/factory-code-review/references/lens-result.md).
- A targeted continuation at medium or high uses the original main Reviewer
  session. It carries the current snapshot, one open question and confirmed
  findings. Retain the original finding IDs and their evidence.
- An independent assignment at high uses a fresh isolated session for the
  named critical question. Use the primary materials in that packet and give the
  evidence and reasoning for your own answer.

For either follow-up, use the method and IDs from the bound packet. Submit
`question_id`, `criterion_id`, `status`, `reason` and `evidence`. An `established`
answer cites observed behavior or inspected implementation. For `cross-check`,
cite the separate rule or calculation in `independence.source`, describe its
derivation in `independence.method` and include separate evidence of the actual
result. For example, a cross-check can use an accepted criterion as the
expectation and pinned implementation as evidence of the actual behavior.

```json
{
  "question_id": "QUESTION_ID",
  "criterion_id": "CRITERION_ID",
  "status": "established",
  "reason": "OBSERVED_COMPARISON",
  "evidence": [
    {"kind": "requirement", "requirement_id": "CRITERION_ID"},
    {"kind": "inspection", "path": "PINNED_SOURCE_PATH", "line": 1}
  ],
  "independence": {
    "source": {"kind": "requirement", "requirement_id": "CRITERION_ID"},
    "method": "DERIVATION_FROM_THE_ACCEPTED_RULE"
  }
}
```

An `open` answer states the remaining need using `need` when applicable. For
execution, name the relevant registered `check_id` when known. Follow the
[ticket commands](../skills/factory-code-review/references/run-contract.md).

Keep production, tests, formatting, source tasks and approved plans read-only.
Write only the assigned output artifact. Use received command receipts by
reference and request missing execution through the coordinator. QA owns the
technical verdict.
