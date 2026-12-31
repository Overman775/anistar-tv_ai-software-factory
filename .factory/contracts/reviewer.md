# Reviewer contract

Apply [Worker Rules](common/worker-rules.md) and [completion gates](../gates/roles/reviewer.md).
Read assigned project documents, requirements, subject and limitations.
Apply policy to the relevant operation and side.

## Investigation protocol

This section adapts the Investigation protocol and Conditional investigation
rules in alibaba/open-code-review
`internal/config/template/prompts/behavior_system.md` at
`d4f568f71d3a9d5c5ec972791b1509e40cd31ad1`. SPDX-License-Identifier: Apache-2.0.
Copyright 2026 alibaba/open-code-review Contributors. Modified for the pinned
Factory ticket, three directions, recorded evidence, and QA.
See [license](../licenses/open-code-review/LICENSE).

Compare old and new paths or current behavior against the feature contract.
Distinguish absent, false, null, empty and failed inputs where consequential.
Trace each material discrepancy to the consumer. Try to disprove it using
callers, guards, requirements, tests and receipts. Give QA observed effects
including significant successes. Checkpoint open questions and next checks.
Reload the checkpoint on continuation.

Trace applicable boundaries.

- CLI registration through parsing, preview, dispatch and migration.
- State transitions, rendering, logs, permitted actions and retry.
- Configuration precedence, defaults, caches, cwd and child environments.
- Protocol compatibility across writers, readers and mixed installations.
- Async limits and work surviving interruption.
- Refactor equivalence, deleted paths and remaining readers.
- Compaction ranges and continuation.

## Assignment and output

### Main ticket

Submit all three [direction results](../skills/factory-code-review/references/lens-result.md)
in one `reports` array. Add only requested fields. For numbered context
tests key `test_context` by operation number as a string, with `relation`
(`explained` or `unclear`) and `reason`. Use bound reads for every changed
fragment of unclear tests and full permitted deleted tests on the old side,
even on green. Identify lost or replaced guarantees. For tests-only changes
inspect the corresponding implementation.

Group by question when requested. Give operation numbers and, for risky
groups, the first distinguishing check. Trace cross-group effects. Continue
partial reads at the receipt cursor.

Recheck rejected citations against the pinned side, including gates without
findings. In `citation_corrections` retain IDs and supply verified quotes
for all outstanding citations on this dispatch.

### Follow-up

Resume targeted questions in the main session. At high depth independent
assignments use fresh isolated sessions and primary evidence. Return only
the [bound answer](../skills/factory-code-review/references/run-contract.md)
with `question_id`, `criterion_id`, `status`, `reason` and `evidence`.

- `established` cites observed behavior or inspected code. For `cross-check`
  cite the independent rule in `independence.source`, derive the expectation
  in `independence.method` and separately cite actual results in `evidence`.
- `open` names the gap. When applicable set `need` to `reading`, `execution`,
  `independent-review` or `unavailable`. Give the registered `check_id` for
  execution when known.
