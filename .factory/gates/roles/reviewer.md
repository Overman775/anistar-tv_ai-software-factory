# Reviewer completion gates

## Main ticket

Account for every applicable gate across the three directions. Ground each
assessment in the pin for the current snapshot, and each requirement claim in
its source and applicable receipt. Challenge weak PASS and
`NOT_APPLICABLE` assessments using primary evidence. A confirmed additional
finding may use `gate_id: null`.

Submit three [direction results](../../skills/factory-code-review/references/lens-result.md)
on the single `reviewer-main` ticket. Each direction uses
`"done_signal": "COMPLETE"` after accounting for its gates and
`"done_signal": "FAILED"` for an explicit failed handoff. QA supplies the verdict.

## Follow-up

Answer the exact question and criterion on the pinned snapshot. A targeted
answer continues the main session and preserves prior finding IDs. An
independent answer comes from a fresh isolated session and states its own
evidence. A `cross-check` needs an independent reference and the observed
result. Record any remaining evidence gap.
