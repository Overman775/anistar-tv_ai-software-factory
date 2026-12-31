---
name: judge
description: "Independently assess an Implement candidate against its source, diff and verification."
---

# Judge

1. Compare the diff to locked intent before reading upstream claims.
   For each new branch, list what its body requires. Can a previously
   valid input pass the guard without meeting those requirements?
   Trace the smallest such example through both versions.
2. Match each criterion to consumers, assertions, specs, docs and original
   [receipts](../contracts/judge.md#verification-evidence). Check feature
   integration, regression coverage and preserved invariants.
3. Finish semantic review even after failed checks. On re-review resolve
   each prior ID and check for new defects. Submit all actionable issues
   in one [result](../contracts/judge.md#review-output).
