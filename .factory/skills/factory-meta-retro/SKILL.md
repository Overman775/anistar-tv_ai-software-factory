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

Use the [Retro role](../../roles/retro.md) and [assignment](../../contracts/retro.md).
In source read `.factory/roles/retro.md` and `.factory/contracts/retro.md`.
Report in the caller's language. Retro investigates. Product or rule edits
belong to an authorized implementation task. A proposal or author check
cannot establish application or independent verification.

1. From the permanent controller checkout start
   `cli meta-retro run init --request REQUEST` with the question and
   `--source-run` or `--source-file`. For this chat supply relevant excerpts
   with authors and order. Record gaps. Add `--source-workspace` for a
   different checkout and `--analysis-only` when requested. Keep the run
   ID on interruption. For a new analysis retain the previous report and
   start a fresh request with current sources.
2. Follow `cli meta-retro run status --run ID`. Claim once. Launch the
   configured Retro worker and bind its observed session. Deliver
   `packet --run ID --dispatch TICKET --handle SESSION`.
3. For uncertain delivery reconcile the existing ticket. Only for confirmed
   nonlaunch use `not-sent` with dispatch, stable request ID and evidence.
   Wait for `spawn` before launch.
4. In both modes the bound worker submits via `report_command`. Check status
   before retry. An unavailable worker leaves an open ticket. Report accepted
   findings, limits and any receipt. Attach available [native usage](../../workflow/usage.md)
   via `--usage-file FILE` and check `status.usage`. Self-improvement and
   Teacher Capture need separate owner requests.

[Credits and source](CREDITS.md)
