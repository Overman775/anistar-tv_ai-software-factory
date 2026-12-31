# Task guidance

The graph selects roles and order. Apply these constraints to the task.

- **Feature.** Split by observable outcome, across layers as needed. Give
  each task one Implementer, clear ownership and an agreed interface.
  Track deferred requirements through integrated verification and acceptance.
- **Bug.** Preserve reproduction and expectation. Use BugHunter for unclear
  causes only. Implementer owns the fix and regression. For access, network
  trust or lifecycle changes require independent Judge even on a tiny diff.
  Test allowed and denied actions.
- **Refactor.** Record invariants. Preserve behavior, assertions, scenarios
  and goldens when adapting setup. Review sensitive changes independently.
  New behavior requires source authority.
- **Small change.** For low-risk copy, style, assets or inert configuration,
  prefer Implementer and focused engine verification. Keep mandatory gates.
  Escalate new risk or uncertainty regardless of line count.
- **Documentation.** Use DocWriter or Implementer for a small scoped update.
  Check sources, links, commands, examples and indexes. Do not run a command
  solely to check prose. Update affected docs before review. New product
  semantics need approval.
- **Read-only.** CodeExplorer locates sources or traces dependencies and
  risk to the requested depth. BugHunter diagnoses from observed and expected
  behavior, steps and evidence. State confidence, unknowns and access needs.
  Save the result in history without invented gates. Only a request also
  authorizing the fix permits subsequent implementation intake.
