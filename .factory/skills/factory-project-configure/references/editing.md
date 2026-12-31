# Project policy editing

Follow [communication](../../../contracts/common/communication.md),
[discovery](../../../contracts/common/code-discovery.md) and
[project policy](../../../contracts/common/project-policy.md). Resolve
skill links from their physical directory, including in Local.

Edit the selected profile and necessary dependencies. In Local use
`.factory/project.yaml`. In source only Init may need to connect the
profile. Leave [workspace selection](../../../workflow/README.md#workspace-selection),
models, permissions and factory contracts intact. Project skills add
no process names. Stop on unsupported schema.

Derive policy from actual project requirements, documents and commands.
Reuse documents by reference. Examples supply syntax. Preserve project
language and machine IDs. Keep unrelated edits, inspect the diff, repair
references on rename or removal. No automatic commit, publication or
migration of active runs.
