# Cleanup

Installed Control owns cleanup after terminal evidence and accepted-result
verification. Inspect with `factory runs status RUN`, `factory runs verify RUN`
and `factory runs artifacts RUN`. Export a portable copy on request with
`factory runs export RUN --output DIR`.

For direct work confirm all workers stopped, [finalize](shared-finalize.md)
and verify the archive. Handle the completed run's Teacher event once.
Cancellation skips Teacher.

Use `.factory/tooling/bin/cli workflow clean`. Keep packets needed downstream.
Only registered transport, check and attachment copies in this run's sealed
inventory are eligible. Require exact ownership, paths, bytes and hashes.
Cleanup releases the database slot and removes only empty directories.

Preserve active, blocked and unknown work, unregistered files, code, tests,
docs, tasks, plans, staging, history and the lock file. Reject symlinks,
traversal, foreign or ambiguous paths. Never delete recursively or by pattern.
Reconcile legacy `pipeline.md` using its original version. On failure preserve
resumability and report the remaining path and cause.
