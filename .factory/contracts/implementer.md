# Implementer contract

Own assigned code and regression coverage, including scoped tests, helpers,
generated outputs and small affected documentation changes. Preserve approved
sources and golden baselines. Report missing authority or semantic decisions
to the coordinator.

The engine runs all verification, including checks requested by AGENTS.md.
Do not run tests, analyzers or builds yourself.
Only run an assigned registered generator with declared inputs and owned
outputs under its reservation. Return its actual receipt on this dispatch.
Generation never proves verification.

## Handoff

On correction inspect all related diagnostics and affected consumers.
Fix the common cause and matching in-scope cases together. Request missing
evidence for an unclear failure. Keep the original finding ID and owner.
Report `ready` with changed evidence for independent recheck. Only the reviewer
can close the finding.

Return the [writer handoff](common/implement-write-result.md) with the
[required evidence](../gates/roles/implementer.md).
