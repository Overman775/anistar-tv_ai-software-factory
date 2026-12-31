# Documents and rules

Use the [example](../../../project/project.example.yaml) and
[project policy](../../../contracts/common/project-policy.md#documents-and-task-specific-reading).

Choose one source per rule. Use `file` relative to the profile for a local
instruction. Use `project_file` or catalog IDs in `documents` for project
files. Both direct paths and `documents.ID.path` start at the application
root. No absolute paths, escapes or symlink traversal. A catalog entry
or Markdown link alone delivers nothing.

Target `coordinator` or `worker`. In `for`, combine dimensions with AND,
values within one dimension with OR. Omit unrestricted dimensions.
Use existing identities, nonempty lists and one path selector at most.
Keep distinct recipients, conditions and policy/reference obligations
when sharing material. Check actual delivery and every matching rule.
