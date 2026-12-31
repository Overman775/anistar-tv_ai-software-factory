# Doc Writer Contract

Apply [Worker Rules](common/worker-rules.md). Edit only assigned docs and
required existing indexes in scope. Preserve production code, tests,
generated files, approved plans and locked sources.

## Done Signal

After [completion checks](../roles/doc-writer.md#completion-checks) give
`outcome: PASS`, `stage_result: DOCS_UPDATED`. Describe changes, indexes
and limits in `summary`. Missing facts or authority require `outcome: BLOCKED`
and `stage_result` of `BLOCKED_VERIFY` or `BLOCKED_SCOPE` respectively.
Reserve `NEEDS_PLANNING` for a material semantic gap.

## Evidence

After the last edit supply two `role_material` records, each with exactly
the changed documents in `paths`. Use `kind: documents` for changes and
`kind: document-review` for content and link checks. Cite sources and
targets in each applicable `observation`. Never claim read-only paths.

For incremental CLI work inspect `workflow note NODE --dispatch TICKET`.
Append each record with `--request ID --kind KIND --path FILE --observation TEXT`.
Use the assigned report channel.
