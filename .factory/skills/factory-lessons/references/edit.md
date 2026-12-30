# Edit a named lesson

Use `factory lessons` from the attached checkout. In source mode use `.factory/tooling/bin/cli lessons`. Read `packet EVENT`.
Read the request and locate the exact ID in the catalog. Run `wait-owner EVENT QUESTION --dispatch DISPATCH` and ask for clarification
if it is absent or ambiguous. Preserve the card's ID, scope and every field outside the requested correction.
For a reported miss, reproduce the original symptom query first. For wrong advice,
compare the action against the cited case and nearest allowed case before editing. Use valid short Obsidian tags and keep roles separate.
When editing legacy terms, preserve their searchable concepts as valid tags.

For an approved proposal, read its retained document from the origin event. Publish that exact document and its approved base revision; do not redraft or rebase the approval. If the base is stale, request new authority.

For an ordinary edit, register the edited card using `graph_inputs.propose_lesson(workspace, Lesson(...))`. Omit runtime-owned sources and edits. Pass the returned ID to
`publish EVENT LESSON_ID --dispatch DISPATCH --revision HASH` using the packet revision. On conflict reread
the packet and compare before retrying.

For either route, confirm the stored edit. For a changed title, trigger or tags, check discovery with the original symptom query (or a natural query in the project language). For a corrected action, replay the reported example. If the check still fails, report the unresolved example. Park the edit with `wait-owner EVENT QUESTION --dispatch DISPATCH` when an owner decision is needed. On success run
`complete EVENT --dispatch DISPATCH`. An editorial change keeps the original incident evidence.

Before sharing an edit, check the whole card and its provenance for private
project references. A local installation edit is not an upstream amendment:
submit the portable change to the factory source through ordinary Git review,
then update the installation. Preserve unknown metadata when editing a card.
