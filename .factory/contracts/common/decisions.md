# Decisions

The coordinator accepts answers. To delegate an estimate, give the exact
question, definition, policy, current inputs and this contract. No external
service required. Skip evaluation where no decisions apply.

## Definitions

Use `decision_files` or inline `decisions`, exclusively. Give each question
an `id`, a full `question` asking one judgment and observable criteria.
Set optional `min_confidence` in [0,1] using labeled cases and error costs.
Omission removes only the numeric floor.

## Accepted answers

Store estimates in `task.policy_decisions` by ID. Every answer needs `source`
(agent or provider/model and metric) and `reason` (specific evidence).
The [validator](../../tooling/factory/decisions/decision_contract.py)
checks every supplied answer, including unused ones. Use its typed values.

- `predicate` (default type). Optional criteria describe both `"true"`
  and `"false"`. Supply `probability` of true. Above 0.5 gives true,
  below gives false, equality stays UNKNOWN. Confidence is `abs(2*p-1)`.
- `choice`. Define at least two `choices` with unique `value` and
  `description`. Return the unique most probable value in `choice`.
  A tie stays UNKNOWN.
- `score`. Define 2–10 ordered, distinguishable `levels` with unique
  `label` and `description`. Return the unrounded mean zero-based index
  in `score`.

For Choice and Score include `probabilities` over every value or quoted
level index, summing to one, plus separate `confidence` in [0,1].
Keep the evaluator's metric. Agent estimates use Jev conventions, without
claiming calibration. Choice uses `(max(p)-1/n)/(1-1/n)`. Score uses
`max(0,1-sum(p_i*abs(i-m))/D)`, with first modal index `m` and
`D=sum(abs(i-(n-1)/2))/n`.

## Authority and revisions

Only an explicitly linked Predicate controls its check. Keep all other
checks and core gates. Choice and Score require an explicit consumer.
They grant no roles, checks, execution or publication rights.

For insufficient data, error, refusal, ambiguity or low confidence keep
the failed source and reason outside accepted answers. Block dependent
steps until a justified answer passes. Change evaluator only under an
explicit process rule. Preserve both origins. Never manufacture estimates.

On material change check each prior answer's applicability to the new
inputs and threshold, even for a fixed Predicate. Keep both evaluations,
sources and reasons. Validate each under its own definitions.

Never drop or retype an accepted answer or weaken true to false in an
active run. Confidence and evidence may change. A new Choice or Score value
or policy threshold requires explicit re-intake. Only decision definitions in
existing policy files may change. Invalidate assignments and checks.
Preserve history, spent budgets and obligations.
