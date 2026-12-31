---
name: factory-planning
description: "Plan a feature or spec, clarify material ambiguity in behavior, scope, architecture or API ownership, and obtain approval of a specific revision. Supports explicit delegated planning. Skip for self-contained implementation, delegation alone or an explicit no-plan directive."
---

# Factory Planning

Plan on request or for a material unresolved choice. A
self-contained execution request can enter Implement directly.

## Entry

Use a prepared source checkout. Report the missing Planning route on
installed-only projects.

Read [project policy in `.factory/contracts/common/project-policy.md`](../../contracts/common/project-policy.md) and run
`.factory/tooling/bin/cli project context --process planning --audience coordinator`.
Before decisions read all documents selected by the project profile in full,
including architecture and structure. Assign the
[plan language in `.factory/contracts/common/communication.md`](../../contracts/common/communication.md) and preserve template headings.

```sh
.factory/tooling/bin/cli planning run init --request REQUEST --task "Authorized goal" --destination docs/plans/PLAN.md
.factory/tooling/bin/cli planning run status --run RUN
```

For an authorized replacement supply the previous public file's SHA-256 with
`--previous`. Record any requested continuation and its authority at intake.
A planning request alone ends at the approved plan.

## Working session

For each role in status, claim before launch. Bind the observed handle with
`planning run bind --run RUN --request REQUEST --dispatch TICKET --handle HANDLE`.
Deliver the bound `packet`. Replay a lost mutation with the same request ID.
On uncertain delivery observe the original handle before any new work.

Use the [working session](references/session-contract.md) and [plan contract](references/plan-contract.md).
Give CodeExplorer a bounded question. Pin each external fact to its
authoritative source and version or record it as unknown. Preserve every
owner answer under its stable question ID. Reopen conflicts without overwriting
either answer. Recommend a choice with consequences. Resolve dependent
questions before drafting. Keep source and delegation together in excerpts.

1. Follow [agent checkpoints in `.factory/contracts/common/agent-checkpoint.md`](../../contracts/common/agent-checkpoint.md).
   Wait for Architect to return. Require a valid Done Signal and handoff
   matching the assignment, complete candidate and evidence before evaluating it.
2. Independently check meaning, then validate the draft. Use `planning run report`
   to record the exact checked bytes and Architect's identity in one
   transaction. Keep the public plan unchanged.
3. Review that digest and record separate approval of the exact revision.
   Only the coordinator publishes approved bytes atomically. Require the
   [planning gate in `.factory/gates/skills/planning/gate.md`](../../gates/skills/planning/gate.md) with approval evidence
   and completion review before handoff.

## Handoff

Return path, ID, revision, approval and remaining boundaries. A blocked
revision leaves the prior public plan intact. An execution sketch grants
no execution authority to start work or publish tasks. Inspect decisions
and receipts with `planning run history --run RUN`.
