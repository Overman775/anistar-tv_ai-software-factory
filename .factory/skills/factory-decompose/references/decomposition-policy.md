# Functional-first Decomposition Policy

## Ownership

On authorization decompose even a plan recommending direct execution.
Keep its scope, decisions, contracts, risks, capability and acceptance IDs.
Task IDs, estimates and delivery structure belong here. Never edit the plan.

## Decomposition Order

Map all capabilities. Set vertical task boundaries, owners, layers,
blockers and dependencies. Estimate development including tests and QA
tooling. Exclude QA execution. Check coverage and both readiness levels.

## Capability Coverage

In the [envelope](staging-contract.md#internal-envelope) mark each capability
`complete` with every delivering task, `external` with owner and handling
but no task, or `out_of_scope` for an explicit exclusion.

## Core Principle and Size

Keep related states and layers together around an independently verifiable
outcome. One task can cover several capabilities. Split only at a real
behavior, state, operation or verification boundary. Estimates advise unless
policy sets limits.

## Output Shape

Each task publishes one Markdown file at `{subject.destination}/{filename}`.
Resolve links and fragments from there. Scope directories are staging only.
For multiple tasks the process adds `epic.md` with the destination directory
name as ID. Package size alone needs no new approval.

## Task Purpose

Use `functionality` for behavior including integration,
`technical_preparation` for a known foundation with named `consumers`,
`research` for an approved unknown with `research_question`,
`timebox_hours` and `expected_result`. Research cannot replace approval.

## Owning Scope and Layers

Use one owning module `[a-z0-9][a-z0-9_-]*` as `scope`. Other components
belong in architecture. `affected_layers` is optional unless policy requires it.

## Typed Contract Grounding

Pick one primary type per task (`backend_api`, `platform_plugin_api`,
`storage`, `local_contract`, `external_contract` or `none`). Preserve URL
targets and behavior-shaping details such as field path, type, nullability,
validation and default. Data impact alone implies no specific API.

## Shared Implementation Detail

Apply [detail](../../../contracts/common/implementation-detail.md) in one plan-level
pass after boundaries stabilize. Use contract-level wording for unverified
anchors. Never invent symbols.

## Dependencies and Branch Stack

Separate `depends_on` prerequisites from `parent_task` branch ordering.
Preserve source SHAs, base, target and VCS policy. Reject cycles. List
only unresolved facts blocking work or acceptance in `blocked_by`.
Generation grants no VCS or publication authority.

## Implemented and Deferred

Keep permanent behavior in `implemented` including its acceptance. Use
`deferred` only for required epic behavior with a later `completed_by` task
and safe `temporary_behavior`. Allow `UnimplementedError` only on paths
proven unreachable in the selected verification mode.

## Developer Acceptance and QA

Separate deterministic checks from device, environment, data and rollout QA.
Only an explicit QA boundary can outlast developer readiness. For mutations
check success, invalid input, no-op without a call, failure and retry as applicable.

## Readiness

### Task ready for epic

Build and verify the slice. Each deferral needs a closer. Use
`contributes_to_acceptance_ids` for partial work with local criteria.
Only a closer depending on all producers claims the combined `acceptance_ids`.

### Epic or standalone ready for `main`

Require full behavior, production integration checks and comprehensive review.
Remove outstanding deferrals, temporary fixtures, stubs, prototypes and
reachable `UnimplementedError`.

## Fast Fix vs Planning Gap

Within authority fix format, copied constraints, Markdown/envelope mismatches,
filenames, layers and unambiguous dependency errors. For missing or conflicting
semantic decisions return `SEMANTIC_GAP` with exact question and evidence.
