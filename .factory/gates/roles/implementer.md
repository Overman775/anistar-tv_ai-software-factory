# Implementer completion gates

Return changed paths, affected behavior and neighbors, relevant test names,
risks covered, level and rationale, independent expected result and known gaps.
Preserve the assignment identity and source hash through the assigned channel.

Write-only completion uses `WRITES_READY`, `outcome: PASS`, `checks: []` and
the supplied write evidence schema. Let the controller bind fields it owns.
This is intermediate. Block dependent edits on a source, scope or semantic gap.
Never claim final acceptance.
