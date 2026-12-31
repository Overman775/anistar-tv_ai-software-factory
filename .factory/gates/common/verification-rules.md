# Verification rules

Check selected ACs, project gates, risks, affected consumers, cumulative
diff and open findings. Preserve valid tests. Require meaningful tests or
self-checks for nontrivial logic. Counts, hashes and production assertions
cannot establish coverage.

Run only assigned checks in order. Never duplicate engine checks. Require
authorization for live access, installation, goldens and publication.
Combine fixes before costly checks. Review and verify the same final
tree including docs. Refresh stale evidence.

No receipt means `NOT_RUN`. Recorded unavailability, interruption or timeout
means `BLOCKED`. Reconcile unknowns before retry. Preserve confirmed `FAIL`
alongside blockers. Distinguish `NOT_APPLICABLE` from `PASS`. Acceptance
requires current authorized receipts.
