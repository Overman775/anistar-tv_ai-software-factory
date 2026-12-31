# Implementation Detail

## Information Lifetime

Planning-only work stops at the durable layer. Plans set behavior,
ownership, contracts and acceptance. Tasks describe local flow, outcomes
and dependencies. Execution briefs give paths, edit order and commands.

## Actionability Boundary

Identify trigger, significant inputs, effect owner, observable result,
unchanged neighbors and checks. Include relevant success, empty, error,
retry and no-op paths. Leave new names and internal structure to the author.

## Risk-Adaptive Depth

- UI — projection, states, design, interaction. Verify passive views never
  navigate, call the network or change state.
- API read — operation, lifecycle, cache, retry and isolation.
- Mutation — writes, persistence, optimistic or confirmed state, no-op
  without a call, rollback and pending changes.
- Navigation or local contract — producer, consumer, binding, result,
  dismissal and preserved host state.
- Integration or concurrency — competing events, accepted and ignored results,
  preserved state and recovery.
- Technical preparation — stable contract, consumers and verification.

## Anchors and Bounded Check

Prefer public, generated or required reuse boundaries. Exact anchors are
optional current references. After coverage stabilizes resolve material
ambiguity from locked evidence or one bounded targeted lookup.
Batch by module or contract across tasks. Allow one narrow follow-up
for a critical unknown. Do not inventory private symbols.

## Human Output and Deduplication

Give each fact once. Reserve full signatures for behavior-sensitive
omission, nulls, serialization, replacement or ordering.

## Escalation

Use contract-level wording for unconfirmed anchors. A missing name alone
is no planning gap. Escalate contradictions or material product, API,
architecture, security, compatibility or acceptance choices with evidence.
Missing facts, tools or access need a specific blocker.
