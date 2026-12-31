# Task Reviewer Contract

[TaskReviewer](../roles/task-reviewer.md) reads the packet directly.
Review and recheck are read-only. Never save the packet to disk. Only a
repair ticket permits edits to named staging Markdown and `task_result.json` files.
Report inaccessible sources as blockers. The coordinator records the verdict
via `returns.assessment` and owns validation, approval, publication and retries.
