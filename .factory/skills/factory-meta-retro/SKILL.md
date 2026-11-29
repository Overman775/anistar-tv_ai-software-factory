---
name: factory-meta-retro
description: "Review how the agent factory works as a whole. Use retrospectives to identify improvements to its environment, instructions, tools, and agent collaboration for future runs."
metadata:
  credits:
    - skill: retro
      author: Matt Pocock
      url: "https://github.com/mattpocock/skills/blob/main/skills/engineering/retro/SKILL.md"
      description: "Session retrospectives that identify improvements to the coding agent's environment for future runs."
---

# Factory Meta Retro

Run one retrospective with the configured Retro worker. Use the caller's
language for the report. The complete procedure is in the
[Retro role](../../roles/retro.md) and [assignment contract](../../contracts/retro.md).

1. Take the owner's scope and question. Use the named run with `--source-run`
   or the named file with `--source-file`. For the current chat, provide the
   relevant excerpt as a local session source with its authors and ordering.
   Identify missing sources. Pass `--analysis-only` when requested.
2. Run `cli meta-retro run init --request REQUEST` with those inputs in the
   permanent controller checkout. Use `--source-workspace` when the source
   belongs to a different checkout. Keep the returned run ID across interruptions.
   If the owner requests a fresh analysis after completion, use a new request
   and current sources. Keep the previous report as a separate record.
3. Follow `cli meta-retro run status --run ID`. Claim once. Launch only the
   configured Retro profile. Bind its observed session and deliver the packet
   obtained with `packet --run ID --dispatch TICKET --handle SESSION`. After
   an uncertain send, reconcile the existing ticket. If transport confirms the
   worker was never launched, use `not-sent` with that dispatch, a stable
   request ID and the evidence. Launch only on the resulting `spawn` action.
4. Return the bound worker's report through `report --run ID --dispatch TICKET
   --handle SESSION --request REQUEST --report FILE`. Display its findings,
   limitations and receipt. An unavailable worker leaves a visible open ticket.
   Attach available [bound native usage](../../workflow/usage.md) with
   `--usage-file FILE`. Check measured coverage in `status.usage`.
   A separate owner request may pass this report to self-improvement or select
   an incident for Teacher Capture.

[Credits and source](CREDITS.md)
