# Dependencies and upstream instructions

Read the linked instructions at execution time for the selected version/platform.
If unavailable, report the missing source; never invent a package or command.
Keep working compatible installs. Record resolved versions; a compatibility range
is not an exact lock. Factory requirements come from this bundle, not app pins.
Factory-managed tools use the personal installation; host MCP registrations follow the selected project scope. See [attachment](integration.md#project-local-scope).
Vendor global defaults are not authorization for global installation.

| Component | Needed when | Source / verification |
| --- | --- | --- |
| Python 3.14, PyYAML and Pydantic v2 | Own factory tools | [Python](https://www.python.org/downloads/), [venv](https://docs.python.org/3/library/venv.html); the installation’s `engine/requirements.txt`, [interpreter setup](integration.md#interpreter) |
| uv | Graphify, or selected Python provisioning method | [Installation](https://docs.astral.sh/uv/getting-started/installation/); factory interpreter setup can use an existing Python 3.14 |
| Git | Repository operations | [Installation](https://git-scm.com/downloads); inspect path/version, no repository mutations for diagnosis |
| System ripgrep | Source discovery and debt-marker search | Verify `rg` on the consuming agent's PATH with its version and a local search. If absent, report the prerequisite and the system installation method. A system install requires separate authorization. [Upstream installation](https://github.com/BurntSushi/ripgrep#installation) |
| Host integration | Selected native host | Actual exposed capabilities and local adapter: [Codex](../../../adapters/codex.md), [Claude](../../../adapters/claude.md); do not install every host |
| Context7 MCP | Required baseline, independent of project stack | [Official setup](https://github.com/upstash/context7#installation); preserve working project-local connection, verify discovery and a public documentation lookup; [MCP integration](integration.md#mcp) |
| Other MCP servers | Only selected additional connections; may be decided later | Obtain official server and host instructions once selected; [MCP integration](integration.md#mcp). Project-scoped setup requires a target directory, not a formed project profile |
| ACPX client | Selected ACP route | [Project installation](integration.md#acp). The owner provides the executor, its connection and provider login. |
| Open Code Review (OCR) | Manual Code Review and Implement, with any agent transport | [Official release assets](https://github.com/alibaba/open-code-review/releases), the installed `engine/factory/ocr-release.json` release manifest and [installation](integration.md#open-code-review) |
| Node/package manager | Only if required by selected external tool | Follow that tool's supported versions and official runtime installation links; not a universal prerequisite |
| Graphify | Optional project discovery | [Project installation](integration.md#graphify), then read the installed skill and check the [corpus exclusions](exclusions.md). |
| GitHub access / gh | Selected GitHub PR capability | Verify an authenticated read from the intended host using its exposed GitHub tool or the explicitly selected `gh` CLI. Check that channel's authentication. [gh manual](https://cli.github.com/manual/) |

Inspect existing Graphify patches, repository hooks and corpus rules before
changing its setup. Use the installed skill for graph operations and keep project
corpus policy in `.graphifyignore`.

## Git skill card

For a requested external skill, put `integration.yaml` in
`~/.factory/factories/current/integrations/fixture-guide/`, using the chosen integration ID.
Replace the example repository and commit with the actual source and its
approved full commit SHA. The repository subdirectory in `skill.path` must
contain `SKILL.md`. Use `.` for a skill at the repository root.

```yaml
source:
  repository: https://example.org/tools/skills.git
  commit: 0123456789abcdef0123456789abcdef01234567
skill:
  path: skills/fixture-guide
  visible: true
```

When pinning a release tag, record its exact `source.version` and the full
`source.commit` to which it resolves. An npm card uses `source.package` and
an exact `source.version`. Show the exact source, revision, skill directory
and visibility before downloading. Use the established owner authorization
for the chosen revision.

## Hook card

The optional `hooks` mapping names versioned Python scripts relative to the
directory of `integration.yaml`. Use existing regular files inside that
directory. Reserved first path segments are `installed`, `.backup-*`,
`.transaction-*`, `.maintenance.lock` and `.skill-links.json`.
The Graphify card uses these hooks:

```yaml
hooks:
  install: hooks/install.py
  postinstall: hooks/bind_skill.py
```

The available keys are `preinstall`, `install` and `postinstall`. Omit phases
that the integration does not need. An `install` override requires an adapter
that explicitly supports it and validates the selected source. Graphify is the
shipped adapter with that support. See the
[execution contract](integration.md#installation-hooks).
