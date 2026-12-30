# Testing Principles

Design tests that detect concrete wrong behavior. Apply within assigned writes
and locked requirements. Role and process contracts own permissions, command
stages and results. [Verification Rules](../../gates/common/verification-rules.md)
own mandatory checks.

## Establish expected behavior

Derive scenarios and expected outcomes from locked requirements/ACs and public
interfaces first. Implementation and author handoffs guide discovery, never define
the oracle. Do not reinterpret requirements to match current code.

Then inspect implementation and existing tests for errors, boundaries, no-ops,
regressions and affected interactions, including unchanged callers. Reuse
adequate coverage and add checks for meaningful uncovered risks. Honor any
coverage thresholds required by the project.

## Choose the lowest level that exposes the defect

- **Unit** isolates a rule or component with controlled inputs or dependency
  responses. Keep setup, execution and cleanup free of real infrastructure,
  including SQLite in memory, Git, filesystem access, child processes and
  external services.
- **Integration** exercises real interaction between components or with
  infrastructure, such as SQLite in memory or on disk, a migration, or an
  adapter. A public entry point can exercise a single integration boundary.
- **E2E** follows a complete user scenario from a public entry point to its
  observable outcome. Identify the user goal and verify its final effect.

Assign each test one level. Use more isolated cases, fewer real integrations and
the minimum set of complete scenarios that covers distinct risks. Keep
representative passing and failing controls at the real boundary. Preserve
shared history where the outcome depends on it. Record environment prerequisites
and measure runtime cost separately from test level. Model evals measure model
decisions and actions separately.

For request replay, Unit feeds the real decision rule the original key and
payload and expects reuse, then changes the payload and expects refusal.
Integration records a receipt, closes and reopens SQLite, and verifies the same
receipt and one persisted execution. E2E submits through the installed CLI,
interrupts after execution, resumes through the public entry point and verifies
the original receipt and one physical execution using an independent witness.

## Test cost

- Before reusing a heavy fixture, name the failure that needs it. Give a
  graph rule two nodes in memory. Use a checkout to test Git behavior.
- Exercise argument combinations in process. Launch a fresh process for
  startup, signals, real pipes or restart behavior.
- Control retry delays with a clock. Coordinate concurrent steps with events.
  Keep real timing when timing itself is under test.
- When testing a transition, let the component produce its result. For example,
  interrupt after the real write and resume. A prebuilt receipt can test a
  reader. If it stands in for another component's output, link the contract
  test that checks its shape against real output.

## Build meaningful checks

- Each added test detects a concrete wrong result. Assert observable behavior.
  Keep setup small and preserve the conditions that expose the failure.
- A test that sets a stub to return `PASS` and then checks that same value only
  verifies the fixture. Feed controlled data through the real component and
  assert the outcome required by its contract.
- Fixtures prepare the state before the action. Preserve actual transactions,
  permissions, races and restarts when the test depends on those effects.
- Deterministic tests: no uncontrolled time, randomness or execution order.
- Keep an overlapping case only when it covers a distinct risk. Keep test
  frameworks and helpers tied to current use.
- Refactor tests protect established behavior and public contracts.

## Protect regressions

Reproduce original failure and verify corrected behavior. When feasible within
assigned checks, demonstrate failure on old behavior and success on the fix in
an isolated reproduction, without reverting the working tree. Otherwise disclose
the evidence limit; never fabricate a red run.

For a disputed regression in neighboring behavior, choose a minimal example
that worked on the accepted base. Check that the fixture reaches the intended
behavior. Where execution is assigned, compare the same input and diagnostics
on the base, the failing revision and the repair when available. Otherwise
hand off the example and the unverified assumption for registered verification.

## Diagnose before changing expectations

Failure may belong to code, test or requirements. Inspect expected behavior,
setup and actual failure before correction; never weaken/delete a valid failing
test for green. Fix only defects within role ownership; report other work with
evidence and affected paths.

Report exact testability/semantic blockers. Never invent a seam, expected value,
public API, behavior or acceptance criterion. Creating a test is not executing
it; report only actual assigned runs and uncovered behavior.
