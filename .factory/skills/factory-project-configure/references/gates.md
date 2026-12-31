# Authoring project gates

Use [policy](../../../contracts/common/project-policy.md#transition-gates)
and [results](../../../gates/result-contract.md). Give each gate a unique
ID outside `factory-*`, an `at` list and either checks or criteria.

- **Implement** — [slice commands](../../../project/examples/gates/roles/authors.yaml)
  at work/docs/verify, [final checks](../../../project/examples/gates/roles/judge.yaml)
  only at verify. Observations require judgment without execution.
  Only [predicate decisions](../../../contracts/common/decisions.md) select checks.
- **Review** — [criteria](../../../project/examples/gates/skills/code-review.yaml)
  at `implement.review` or `code-review.complete`. Use system-design,
  runtime-safety or verification-quality. Give standalone Review commands
  their own `code-review.complete` gate without decisions. Register optional
  [follow-up tests](../../factory-code-review/references/run-contract.md#decisions-and-tickets)
  separately at `code-review.followup` as independent, read-only filtered slices.
- **Decompose** — exclusive `decompose.complete` commands for the whole
  bundle. Use [gate.yaml](../../../project/examples/gates/skills/decompose/gate.yaml),
  [check.py](../../../project/examples/gates/skills/decompose/check.py)
  and the [script contract](../../../project/examples/gates/README.md#проектная-проверка-декомпозиции).
  Pin the script after `{python}` in argv and include it in inputs.
  Preserve graph validation and TaskReviewer approval.

Gate files resolve from the profile. Use application-relative cwd, scripts
and exact inputs including dependencies outside task scope. Use argv without
shell expansion. Put prerequisite IDs in `after` with matching applicability
at every boundary. Check and criterion filters accept paths only.
Test new check code on valid, rejected and execution-error cases.
