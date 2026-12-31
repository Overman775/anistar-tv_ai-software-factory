---
name: factory-pr
description: "Prepare, create, update and follow up GitHub pull requests for the factory: PR descriptions, evidence, checks, review discussions and explicitly requested merge. Use for prepare PR, create PR, description PR, check checks, analyze comments, merge PR. Technical code review uses factory-code-review."
metadata:
  credits:
    - skill: show-me
      author: Dex Horthy
      organisation: Humanlayer
      url: "https://github.com/humanlayer/skills/blob/main/plugins/show-me/skills/show-me/SKILL.md"
      description: "Concise visual explanations using diagrams, pseudocode, call trees and diff sketches."
    - skill: pr
      author: Matt Pocock
      url: "https://github.com/mattpocock/skills/blob/main/skills/engineering/pr/SKILL.md"
      description: "PR descriptions built around Summary, Evidence and Merge Danger, with credit to show-me."
---

# Factory PR

Follow [communication](../../contracts/common/communication.md).
Use the [checkout launcher and scope rules](../../contracts/common/project-policy.md)
for `project context --process pr --audience coordinator`. Read the selected material.

## Scope and tools

Do only the requested operation. A description returns Markdown. Route
technical review to `factory-code-review` and authorized fixes with discussion
and current diff to `factory-implement`.

Commit, push, publication, replies, reviews, resolution, approval, merge,
auto-merge, deletion and release each need explicit scope. Honor existing
authorization. PR creation or local approval grants no other rights.
Follow project VCS rules.

Inspect connected GitHub tools and schemas first. Use Git locally. For a
missing remote operation see [CLI](references/cli.md). Check `gh` access separately
without changing credentials. If blocked keep the draft and identify the gap.

## Repository context and evidence

- Resolve host and repository from remote or PR URL. Read AGENTS.md,
  template, VCS rules and applicable specs. Preserve user work. Inspect
  local branch, status and diff. Distinguish staged and unstaged bytes
  from committed changes.
- Bind task, final changes and checks to actual base/head repositories,
  refs, SHAs and merge-base including forks. Get all relevant pages of
  files, comments and reviews. Obtain complete patches or mark gaps.
  Recheck head after reading. On change reassess diff and affected evidence.
- Verify matching Implement results. For combined requests take results and
  tested file hashes before cleanup. Keep no separate archive or handoff.
  Report missing history and checks.

## Write the PR

Use repository title conventions, language and terminology (see GLOSSARY.md).
Fit these concerns into the template or use the headings below.

### Summary

State the problem and resulting behavior. A sentence may suffice. Place
helpful illustrations beside the explanation. Label diff sketches, pseudocode,
trees or Mermaid. Show a whole logical block for mostly new code, necessary
ownership or ordering context, or a copyable example. Link larger excerpts.

### Evidence

Show observed **Before** and **After** or say which is missing. Prefer
comparable screenshots for UI, regression results for behavior and preservation
checks for refactors. Tie exact commands and results to tested bytes or commit.
Separate local, CI, fixtures, live and manual evidence. Link durable sources.
Live tests and golden updates require explicit scope.

### Merge Danger

Explain **Door** (one-way or two-way, rollback cost and persistent data,
migration or external effects) and **Blast Radius** (affected flows,
consumers, platforms, contracts and consequences). Include material uncertainty.

## Publish and follow up

Before writing verify destination, target, head and exact content. Use
structured body arguments. Check for an existing source/target PR before
creation and after uncertain outcomes. Establish the state of any match.
Retry only with creation authority and reliable proof of absence. Read back,
report URL and attach created PRs when supported. Drafts may list gaps.

Distinguish conversation, formal review and inline threads. Preserve author,
URL, full body and replies. For each inline comment record the original
commit, path, side/line and original position. Check applicability to current head. Use the required
identifier. Never substitute a REST root ID for a GraphQL thread ID or vice
versa. Read the full relevant thread.

## Merge readiness

- Check current head, target, draft, conflicts, merge state, protections
  current merge policy, review and CI requirements. Require completed
  technical review and fresh applicable local gates in project order. Report names, tested
  commits, failures and gaps. Absent CI proves nothing. Any unmet gate blocks.
- Preserve agreed stack dependency SHAs. Never infer a stack from size.
  Partial tasks need verified implemented work and each deferral's
  `completed_by`. Finished features require full acceptance and production
  contract checks. No required deferrals or reachable temporary stubs,
  fixtures or `UnimplementedError`. Fixture success proves no live behavior.
- Recheck head immediately before merge. Pass the expected head SHA. On
  change reassess before retry. Never bypass protections. Confirm the
  actual result. Branch deletion remains separate.

## Attribution

See [CREDITS.md](CREDITS.md) for Dex Horthy / Humanlayer and Matt Pocock.
