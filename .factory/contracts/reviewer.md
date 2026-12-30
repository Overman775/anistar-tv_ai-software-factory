# Reviewer Contract

Use [Worker Rules](common/worker-rules.md) in standalone and embedded Code
Review. Read the [Reviewer gates](../gates/roles/reviewer.md) and use the
output contract for the assigned job.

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

## Investigation protocol

This section adapts the Investigation protocol and Conditional investigation
rules in alibaba/open-code-review
`internal/config/template/prompts/behavior_system.md` at
`d4f568f71d3a9d5c5ec972791b1509e40cd31ad1`. SPDX-License-Identifier: Apache-2.0.
Copyright 2026 alibaba/open-code-review Contributors. Modified for the pinned
Factory ticket, three directions, recorded evidence, and QA.
See [license](../licenses/open-code-review/LICENSE).

1. Establish the intended behavior and the actual changes. Turn material
   discrepancies into specific questions, including changes outside the intent.
2. Reconstruct old and new paths for each trigger and precondition. Check the
   values and states that can reach the path, including absent, empty, and failed inputs.
3. Follow the change to its actual consumers and consequences. Extend reading
   when a relevant assumption lacks evidence.
4. Test the explanation against alternative callers, unchanged paths, and the
   assertions the tests really make. Separate an existing limitation from a
   defect caused or exposed by this change.
5. Submit supported conclusions with evidence. Keep questions open when
   the available facts cannot settle them.

Choose the branches that apply to the change.

- CLI: follow registration, parsing, preview, dispatch, and public examples.
- State or status: follow the producer, transitions, renderer, and available actions.
- Configuration or environment: check precedence, defaults, isolation, and old installations.
- Wire format: check producers and readers, explicit nulls, and strict versus tolerant decoding.
- Async, timeouts or budgets: identify what is bounded and what happens after interruption.
- Refactoring: follow moved responsibilities and verify observable equivalence.
- Deletion or rename: inspect the old side and trace readers that still rely on it.
- Truncation or compaction: record which data was delivered and what must be read next.

Apply a project instruction to the actual operation and the relevant side. For
example, the AniStar project allows CLI output on stdout and requires Logger
where its logging rule applies. Prove any disclosure from the pinned code or
observed behavior. When the finding depends on a project norm, cite the
delivered instruction and exact passage. Cite source conclusions with path,
side, line and a short exact quote in the direction result for the snapshot.
Use `old` for removed text and `new` for candidate text. Before resubmitting,
check each rejected location against that side of the pinned source, including
citations in gates with no findings.
The `snapshot_id` belongs to the direction result, not an evidence object. The `citation_corrections`
field lists findings awaiting source clarification. Resubmit each correction
under its original ID with a verified quote for each outstanding citation.
Explain behavior before and after for a material change
that meets the task. Include the affected consumer and supporting evidence.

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

For mixed changes, the primary diff is accompanied by a list of changed test
paths. If their relation to the task is unclear, read the actual changed
hunks using the ticket and track the result. Read the full old source of each
permitted, completely removed test file even after a green run. Find the same
guarantee in a replacement test or report the specific loss of coverage. In a
tests-only assignment, investigate the guarantees changed by the tests and read
the related implementation as needed.

If the ticket contains a group layout request, propose question-led assignments
using its operation numbers. For a risky group, give a first check and the
observation that distinguishes the plausible outcomes. Own work across group
boundaries. Continue partially delivered material through the next line in the
reading receipt.

When evidence settles a material hypothesis, record the question, conclusion
and evidence reference against this snapshot. For an open question, record the
missing evidence and next check. On continuation, reload the accepted
checkpoint for your assignment.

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
