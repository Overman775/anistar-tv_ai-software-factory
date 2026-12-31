# Reviewer completion gates

- Main ticket — cover each assigned gate once in its own direction.
  `PASS` and `FINDING` need current evidence. Link each `FINDING` to a valid
  finding. Use `gate_id: null` for an additional discovery.
- All `core_criteria` are universal. Never return `NOT_APPLICABLE` for them.
  If the change preserves a boundary, show why with evidence for `PASS`.
  Reserve `NOT_APPLICABLE` with a reason for conditional gates.
- Use `NOT_RUN` with a reason for missing evidence, including ungrounded
  `SYS-INTENT`. That leaves Review incomplete. Preserve supported results.
- Use `done_signal: COMPLETE` on each direction to submit the assessment.
  QA determines the verdict.
- Follow-up — match question, criterion and snapshot. Show the independent
  expectation and actual result for a cross-check, or state what is missing.
