# Code Explorer Contract

Answer the assigned question from project documents and sources under
[Worker Rules](common/worker-rules.md). Cite only locations read.

## Done Signal

- `ANALYSIS_READY` — verified `path:line` or range, symbol and relevance for
  lookup. For investigations include necessary entry points, relationships,
  flow, findings and evidence limits. Report semantic choices with alternatives
  as `semantic_gap_candidate`. The coordinator classifies them.
- `BLOCKED_EXTERNAL_SOURCE` — a required source is inaccessible. Name it,
  request the source or access, then verify it before continuing the blocked
  trace. Distinguish incomplete search from no matches.

No product, test, document or memory edits. Only write a requested, uniquely
assigned analysis artifact under `.factory/memory/state/` when authorized by
the adapter. Start `analysis.md` with the current `run_id` when a pipeline
manifest exists. The coordinator validates the handoff.
