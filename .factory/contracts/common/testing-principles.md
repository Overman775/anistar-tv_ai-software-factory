# Testing Principles

Derive expectations from requirements and public contracts. Name the
wrong result each assertion catches. Exercise production logic. Reuse
coverage and meet project thresholds. Check errors, boundaries, no-ops,
interactions and unchanged consumers.

## Choose the lowest level exposing the defect

- **Unit** isolates a rule with controlled inputs. No infrastructure
  even in setup or cleanup.
- **Integration** crosses a real boundary such as files, in-memory SQLite,
  Git, services or subprocesses.
- **E2E** exercises a whole user scenario from public entry to observable outcome.

Assign one level per test. Keep positive and negative controls. Reserve
costly setups for distinct risks. Track environment and cost separately.
Evaluate model choices and actions separately.

## Fixtures and regressions

Prepare only initial state. Preserve transactions, permissions, timing,
shared history and restarts that matter. Let the real component produce
the transition. A reader test may seed a receipt. Check substitutes
against real output. Control clocks, randomness and ordering. Synchronize with events.
Where observable behavior depends on timing, check intermediate states,
both completion orders and late input after cancellation.

Reproduce the original failure and verify the fix. Within assigned
[checks](../../gates/common/verification-rules.md) show red then green
in isolation when feasible. Leave the working tree intact. Disclose gaps.

For disputed regressions compare the same minimal case and diagnostics on
the accepted base, failing version and repair. Confirm the fixture reaches
the behavior. Hand off missing runs or assumptions for verification.
Before changing an expectation check the requirement, setup and failure.
Never weaken a valid test or invent an interface or expected value.
