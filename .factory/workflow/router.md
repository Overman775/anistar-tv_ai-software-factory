# Router

Runtime selects profiles and dispatches work. Apply the same constraints in authorized direct runs.

## Select the team

Record outcome, scope, sources, unknowns, mandatory checks and risk rationale.
For new scope after completion start a fresh run. Prior results inform
the work but cannot verify a changed candidate.

- Low risk requires a local reversible change, a clear test and intact public and sensitive boundaries.
- Reassess public contracts and consumers across packages. Access decisions are material even in a one-line diff. Test permitted, boundary and denied cases against the authorized rule at the consumer.
- Implementer owns code and regression tests. The engine runs registered
  Verify on the changed bytes before independent Judge review.
- Require Judge for non-low risk, integration, protected public writes,
  requested independent review or a Judge observation.
- Keep configured Code Review and final Verifier on the combined candidate.

Use the default eligible profile per role. Respect pinned configuration,
owner limits, protected surfaces, capabilities, adapter, slots and quota.
Report unmet requirements.

## Assign and revise

Follow `runs watch RUN` and inspect `runs status RUN`. Record scope or risk changes. Reconcile unknown effects before replacement. Workers report facts and questions. Only the coordinator assigns successors.

## Named profiles and escalation

[Correct](README.md#correct-a-failed-assignment-or-hand-off-a-blocker) after all assignments terminate.

- Count distinct rejected author dispatches per task and profile including this one. `quality` requires current terminal evidence of a confirmed author defect for both FAIL and diagnosed `BLOCKED_STATIC_FAILURE` (cause `static`). For unusable output show attempted work, unmet requirement and evidence. Exclude `WRITES_READY`, silence, ordinary BLOCKED and transport delays.
- Return code and test defects to their author. Use BugHunter for unclear causes. Hold `environment` and `requirements` issues for resolution without escalation.
- Preserve scope, role permissions and counters. Refer exhausted repair or recovery budgets to a human. Below `escalation.after_failed_attempts` retry the profile. At threshold (one includes the first rejection) check owner constraints and capabilities before switching to the next configured profile in a fresh session. Hold forbidden transitions for the owner without charging a repair. The last profile uses remaining task budget.
- For the first supplemental test or static failure after successful full Verify, `baseline_repair` keeps the first author without profile rejection only when dispatch, `WRITES_READY` and both snapshots match the unchanged initial candidate. Reservation still spends a task repair.
- For unchanged resubmissions, `inherited_writes` records prior dispatches that changed the shared inputs of a previously passing static check. The authorized writer keeps the repair. Charge the task budget on reservation and exclude this dispatch from profile rejections. Only the engine can establish this attribution.
