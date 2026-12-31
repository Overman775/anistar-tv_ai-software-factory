# Review principles

Main Reviewer and Implement Judge cover all three directions. Follow-ups
answer their assigned question. Audit includes existing defects in scope.
Apply pinned rules. Challenge unsupported PASS and NOT_APPLICABLE.

## 1. Understand first

Use [discovery](code-discovery.md). Trace inputs, contracts, state and
outputs through every caller, unchanged consumers, tests, fixtures,
configuration and exports. Read beyond the diff. Tie branch and PR
findings to the change. Compare disputed regressions on old and new paths.

## 2. Look for

- **System design.** Check ownership, layers, dependencies and contracts.
  For excess complexity show the cost, available helpers and a bounded
  behavior-preserving replacement. Line count alone proves little.
- **Runtime safety.** Check boundaries, errors, cancellation, shared state,
  data loss, races, trust, access, injection, secrets and randomness.
  Ground performance claims in actual workload and growth. Label estimates.
- **Verification quality.** Check gaps and excess against requirements and
  [verification rules](../../gates/common/verification-rules.md). Trace real
  inputs to assertions. Identify an independent expectation and the defect
  each test catches. Check negative paths and displaced guarantees.
  Verify fixes against original failures. Attribute prior evidence.

## 3. Check before you report

Recheck trigger, consequence and missing guards. Check dynamic uses before
calling code dead. Verify accepted `factory-debt:` limits against current
requirements and load. Comments cannot waive mandatory behavior.

## 4. Output

Give trigger, cause, impact, primary evidence and smallest in-scope fix.
State gaps and next checks. Preserve IDs, assigned fields and verdict
authority. Honor JSON-only requests.
