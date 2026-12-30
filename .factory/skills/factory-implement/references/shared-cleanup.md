# Cleanup

Installed Control owns cleanup after terminal evidence and accepted-result
verification. Use `factory runs verify RUN`, `factory runs status RUN`, and
`factory runs artifacts RUN` to inspect the accepted project record. An
explicit `factory runs export RUN --output DIR` creates a portable copy when
needed; it is not a permanent per-run archive. Keep active, blocked and unknown
work. Source-development manual cleanup below preserves closed history and
planning/decomposition staging.

For direct runs, follow [Finalize](shared-finalize.md) through archive verification
and the completed run's Teacher handoff. Cancellation skips Teacher.
After all workers stop, invoke `.factory/tooling/bin/cli workflow clean`.
Keep packets while downstream work may need them. Cleanup verifies terminal history
and each removal path against the run inventory. It removes only exact registered
working copies of transport, checks and attachments with verified ownership and
hashes, then releases the current run slot in the workflow database.
It removes directories only when empty.
Reject symlinks, directories, traversal, foreign paths and ambiguous ownership.
Unknown files remain. Do not delete application code, tests, docs, source tasks,
approved plans, another skill's state or any history record.

For an old `pipeline.md`, do not translate or delete it automatically. Reconcile
its original run and use that version's ownership/terminalization procedure.
The operating system releases the workflow lock when its holder exits. Keep the lock file in place.

If history writing, runtime termination or exact deletion fails, report the
remaining path/reason and preserve resumability. No `rm -rf`, wildcard deletion,
recursive pruning, or cleanup of another run to make a new start succeed.
