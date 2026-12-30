# Worker permissions and handoff

Use only the intersection of the resolved profile, role and actual host grants
for read, edit, commands, web and MCP. Follow the supplied qualified names and
exposed schemas. Never emulate forbidden access through another tool.
`commands: false` forbids all shell and subprocess calls, even read-only helpers.
`enforcement: instructions` is behavioral. Never downgrade `required` enforcement.

Leave provider setup and session management to the coordinator. Missing tools
or denied permissions block dependent work. Report the blocker, never PASS.
Return the assigned artifact through the specified handoff channel.
