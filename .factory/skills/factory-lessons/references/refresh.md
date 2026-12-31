# Maintain the lesson catalog

Compare the request with current cards and evidence within scope. For a reproducible retrieval or advice defect give the coordinator the ID, failed example and expected action. Keep the review pending until targeted Edit is queued.

## Explicit deletion

Compare `delete_snapshot` to the current card and check incoming `replaced_by` links. If changed or referenced, preserve the cards and park the question before asking. Show differences or referring IDs. Only a new owner request authorizes a changed revision. A missing retro source or an audit alone never authorizes removal.

Run `delete EVENT --revision HASH --dispatch DISPATCH` with the pinned hash, including on retry. Verify absence and complete. If already absent on resumption report that and complete.

## Audit and transfer

For a merge publish the existing survivor first. Update obsolete cards using their own revisions and `replaced_by` pointing to the active ID. Preserve sources and allowed counterexamples. Verify all intended changes before completion. For a skill change compare both wordings on the same cases and return the evidence for review.

Source runtime cards live in `.factory/memory/lessons/{project,factory}/`. In an installation review project cards in `.factory/lessons/` through project Git. Propose portable procedures with a recognizable trigger and test through factory Git in `factories/current/lessons/`, then update the installation.

Review the whole transfer, including metadata and links. Retain an approved source accessible to the recipient. Exclude private incidents, local paths, event IDs, settings, archives and user instructions. Resolve ID collisions by comparing both cards and selecting an authorized edit or distinct ID.
