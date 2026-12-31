# Gate result

The transition owner validates checks against the accepted policy.
Each gate governs one transition. Return the following fields.

- `gate_id`, `boundary`, `subject` identifying the transition and work
- `policy_hash`, `artifact_hash` for the rules and inputs
- `checks` with unique required `id`, `status`, `message` and nonempty `evidence` references
- `status` derived from all required checks

A confirmed violation gives FAIL. Otherwise missing, stale or unavailable
evidence gives BLOCKED. Require all PASS for PASS. Preserve blockers even
on failure. Unknown or duplicate IDs never satisfy requirements.

Reassess applicability when policy, assignment or inputs change. After all
writes verify the final candidate. Recheck identity, policy, prerequisites
and current receipts immediately before transition. Retain old receipts
and counters. Verification spends no repair. Revisions reset no limits.
Where a limit prevents fresh evidence, hold that transition for the
authorized owner per exhaustion policy. Continue unrelated checks.

## Authorized outcomes

- Planning validator `ok=true` covers preflight only. Completion still
  needs semantic review and approval of this revision.
- Standalone Code Review `COMPLETE` closes the local report, including
  `NEEDS_WORK`. It grants neither code acceptance nor publication.
- Decompose opens local task assembly only after fresh checks and
  independent approval. Implementation and external publication each
  need separate user authority.
- Implement requires the current source, identity and verification receipts.

Inspect the map with `.factory/tooling/bin/cli catalog`. Project additions
come from `gate_files`. The `factory-` prefix is reserved.
[Gate validation](../tooling/factory/gates/gate_contract.py) checks structure
and evidence bindings. It cannot authenticate model output, judge meaning or grant permission.
