# Implement write handoff

Use the assigned [report channel](implement-handoff.md). Leave verification to the engine.

**Implementer** — submit `write_result` on `PASS`, including after generation.

- `code` lists owned code paths.
- `tests` lists scoped regression files or IDs from `regression_check_ids`.
- Choose owned changed documentation paths in `docs` or a nonblank string
  in `docs_current` explaining why current documentation still applies.

For incremental CLI delivery use `workflow handoff NODE --dispatch TICKET --request ID`
with `--code`, `--test`, `--docs` or `--docs-current`. Omit the request to see
missing evidence.
