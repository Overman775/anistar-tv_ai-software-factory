# Factory Planning Working Session

## Artifact

Resume by run ID. Use SQLite evidence, cited questions, owner answers,
draft and review. Continue assignments from their bound packet.

## Minimum Working Map

Record outcome, fixed source, exact directive and requested continuation.
Track facts with evidence level and location, choices and authority,
dependencies, contradictions, exclusions, research and external handling.
Keep `USER_DECISION` open against a stable question ID. No revision,
approval or task metadata here.

## Recursive Question Loop

Before asking, build a working map. Batch project and external research
by contract and reuse evidence across the session. Verify authoritative
source and version. Allow one narrow lookup follow-up for a
critical contradiction or blocker.

- Ask only material choices. Explain alternatives, impact and recommendation.
  Ask dependent questions one at a time. Batch only independent decisions.
- Under explicit delegation settle `ASK` choices with rationale and provenance.
  A missing required fact remains `BLOCK`.
- After every answer or delegated choice append it with its source.
  Check against code and prior decisions. Keep conflicting answers.
  Reopen affected branches across capabilities, flows, ownership,
  contracts, readiness, QA and handoff.

Before any candidate resolve every material branch or explicitly bound it
as `EXTERNAL`, `RESEARCH` or `OUT_OF_SCOPE`. An unresolved required fact
means `BLOCKED_REQUIREMENTS` regardless of question count.

## Candidate and Preflight Loop

Require Architect's full draft and any sketch on the dispatch.
Independently check meaning, coverage, architecture, external handling,
QA and decision sources. Resolve semantic gaps with the owner or
delegated authority before validation. Then run
`cli planning validate --phase draft --plan CANDIDATE --json` and follow
[draft recording and approval](plan-contract.md#transactional-persistence-and-approval).
