"""Bind the reviewed Graphify agents skill to its pinned runtime."""

import hashlib
import os
import re
import shlex
from pathlib import Path

from factory.integrations.contracts import IntegrationError
from factory.integrations.graphify import (
    AGENTS_COMMIT,
    AGENTS_VERSION,
    launcher_path,
    protect_launchers,
    python_path,
    shared_python_path,
    skill_directory,
)

# SKILL.md is graphify/skill-agents.md at AGENTS_COMMIT. References come from
# graphify/skills/agents/references; the wheel installer adds the version stamp.
CATALOG = {
    ".graphify_version": "8535f633ef07c0994b926d858d23898c224e9c555a24cf4e476ab933065b43b1",
    "SKILL.md": "8f72895893b6e46d8da42ff9e6f41c3e6990ded70c0d7c2449e14afb622bdaa4",
    "references/add-watch.md": "1e77351815547334c7e030f018dba513b303d397bf73d11fac47df03ace3b3f4",
    "references/exports.md": "13ecd58be3826dc0172222579cf66ae64c5c1b780c468d40f4f7ca3e2b0f35b4",
    "references/extraction-spec.md": "c21c9fbffec8a65f3fc8ad93c34ec698633846c3ba3a0e3543c71b1a32a6cad5",
    "references/github-and-merge.md": "e5ebd90c7686f50363ff7a535556bc2f596d4c47ec1e6c8b95e11e36a0dfea2b",
    "references/hooks.md": "7910939007ada7966681da02467302f6f1f7c392f42edecd35994aa639e4dee0",
    "references/query.md": "314e98daa21478e697643ec5b7cef5a35d04c4eb410037b37e22ac457610a147",
    "references/transcribe.md": "676a1e39aa6d43cdfcc416ec56616e36f7bad74066a82bd33a9485515b9a865c",
    "references/update.md": "66a13120e96344c0c5c39c54d899b94244c1f50dad6b093af3d633f0a44a3654",
}

SETUP = """## Project command setup

Use the absolute `SKILL.md` path from **this project skill's discovery entry**.
Set `GRAPHIFY_SKILL_FILE` to that path as a quoted shell value. Source the
following helper in the same shell as each command group below or in a reference.
It resolves the discovered link, checks both executables, and changes to the
project root. Resolve explicit relative caller paths before changing directory.

```bash
: "${GRAPHIFY_SKILL_FILE:?Set the discovered absolute SKILL.md path}"
. "${GRAPHIFY_SKILL_FILE%/*}/scripts/project-env.sh" || exit $?
```

Use the resulting `"$GRAPHIFY_CLI"` and `"$GRAPHIFY_PYTHON" -I -B` as written.
If setup fails, report the Graphify error and stop. Repeat setup in a new shell.

In PowerShell 7 set `$GRAPHIFY_SKILL_FILE` to the same absolute discovery path.
Dot-source the PowerShell helper and use `& $GRAPHIFY_CLI` or
`& $GRAPHIFY_PYTHON -I -B`. Translate Bash syntax in examples to PowerShell.

```powershell
. (Join-Path (Split-Path -Parent $GRAPHIFY_SKILL_FILE) 'scripts/project-env.ps1')
```

"""

PROJECT_ENV = r"""# Source from Bash with GRAPHIFY_SKILL_FILE set to the discovered absolute SKILL.md path.
case "${GRAPHIFY_SKILL_FILE-}" in
    /*/SKILL.md|[A-Za-z]:/*/SKILL.md) ;;
    *) printf '%s\n' 'Graphify requires the discovered absolute project SKILL.md path.' >&2; return 1 ;;
esac
if [ ! -f "$GRAPHIFY_SKILL_FILE" ]; then
    printf 'Graphify project skill is missing at %s. Run integrations install graphify.\n' "$GRAPHIFY_SKILL_FILE" >&2
    return 1
fi
case "$GRAPHIFY_SKILL_FILE" in
    */.agents/skills/graphify/SKILL.md|*/.claude/skills/graphify/SKILL.md)
        GRAPHIFY_PROJECT=$(CDPATH='' cd -P -- "${GRAPHIFY_SKILL_FILE%/*/*/*/*}/" && pwd -P) || return 1 ;;
    *) printf '%s\n' 'Use this project’s Graphify discovery link.' >&2; return 1 ;;
esac
GRAPHIFY_SKILL_DIR=$(CDPATH='' cd -P -- "$(dirname -- "$GRAPHIFY_SKILL_FILE")" && pwd -P) || return 1
GRAPHIFY_INSTALL=@INSTALL_SH@
@VERIFY_SH@
if [ "$GRAPHIFY_SKILL_DIR" != "$GRAPHIFY_INSTALL/skill" ]; then
    printf 'Graphify discovery link differs from the pinned installation: %s\n' "$GRAPHIFY_SKILL_DIR" >&2
    return 1
fi
GRAPHIFY_CLI=$GRAPHIFY_INSTALL/@CLI_PATH@
GRAPHIFY_PYTHON=$GRAPHIFY_INSTALL/@PYTHON_PATH@
for graphify_program in "$GRAPHIFY_CLI" "$GRAPHIFY_PYTHON"; do
    if [ ! -f "$graphify_program" ] || [ ! -x "$graphify_program" ]; then
        printf 'Graphify project executable is missing or unusable at %s. Run integrations install graphify.\n' "$graphify_program" >&2
        return 1
    fi
done
export GRAPHIFY_NO_AUTO_REFRESH=1
cd -- "${GRAPHIFY_PROJECT:-/}"
"""

PROJECT_ENV_POWERSHELL = r"""# Dot-source from PowerShell 7 with the discovered absolute SKILL.md path.
if (-not $GRAPHIFY_SKILL_FILE -or -not [IO.Path]::IsPathFullyQualified($GRAPHIFY_SKILL_FILE)) {
    throw 'Graphify requires the discovered absolute project SKILL.md path.'
}
if (-not (Test-Path -LiteralPath $GRAPHIFY_SKILL_FILE -PathType Leaf)) {
    throw "Graphify project skill is missing at $GRAPHIFY_SKILL_FILE. Run integrations install graphify."
}
$discovery = [IO.Path]::GetFullPath($GRAPHIFY_SKILL_FILE)
if ($discovery -notmatch '[/\\]\.(agents|claude)[/\\]skills[/\\]graphify[/\\]SKILL\.md$') {
    throw 'Use this project’s Graphify discovery link.'
}
$GRAPHIFY_PROJECT = $discovery.Substring(0, $discovery.Length - $Matches[0].Length)
if ($GRAPHIFY_PROJECT -match '^[A-Za-z]:$') { $GRAPHIFY_PROJECT += '\' }
@VERIFY_PS@
$skillDir = Get-Item -LiteralPath (Split-Path -Parent $discovery) -ErrorAction Stop
if ($skillDir.Attributes -band [IO.FileAttributes]::ReparsePoint) {
    $skillDir = $skillDir.ResolveLinkTarget($true)
}
$GRAPHIFY_SKILL_DIR = $skillDir.FullName
$install = Get-Item -LiteralPath (@INSTALL_PS@) -ErrorAction Stop
if ($GRAPHIFY_SKILL_DIR -ne (Join-Path $install.FullName 'skill')) {
    throw "Graphify discovery link differs from the pinned installation: $GRAPHIFY_SKILL_DIR"
}
$GRAPHIFY_CLI = Join-Path $install.FullName '@CLI_PATH@'
$GRAPHIFY_PYTHON = Join-Path $install.FullName '@PYTHON_PATH@'
foreach ($program in @($GRAPHIFY_CLI, $GRAPHIFY_PYTHON)) {
    if (-not (Test-Path -LiteralPath $program -PathType Leaf)) {
        throw "Graphify project executable is missing at $program. Run integrations install graphify."
    }
}
$env:GRAPHIFY_NO_AUTO_REFRESH = '1'
Set-Location -LiteralPath $GRAPHIFY_PROJECT -ErrorAction Stop
"""

STEP_ONE = r"""### Step 1 - Record the scan root

Use the project command setup above. Pass the scan directory on its own line in
the quoted heredoc below. The build records the project interpreter in
`graphify-out/.graphify_python` for existing hooks. Skill commands use the
interpreter from project command setup every time.

```bash
"$GRAPHIFY_PYTHON" -I -B -c "
import sys
from pathlib import Path

scan = Path(sys.stdin.readline().rstrip('\n')).resolve(strict=True)
if not scan.is_dir():
    raise SystemExit(f'Graphify scan path is not a directory: {scan}')
out = Path('graphify-out')
out.mkdir(exist_ok=True)
(out / '.graphify_python').write_text(sys.argv[1], encoding='utf-8')
(out / '.graphify_root').write_text(str(scan), encoding='utf-8')
" "$GRAPHIFY_PYTHON" <<'GRAPHIFY_ROOT_EOF'
INPUT_PATH
GRAPHIFY_ROOT_EOF
```

"""

CLI = re.compile(
    r"(?m)(^[ \t]*(?:#[^:\n]*:[ \t]+)?|(?<=`)|(?<=\$\())graphify "
    r"(?=(?:export|query|extract|benchmark|reflect|path|explain|clone|merge-graphs|"
    r"cluster-only|update|hook)\b)"
)
PYTHON = "$(cat graphify-out/.graphify_python)"


def reject(reason: str) -> IntegrationError:
    return IntegrationError(
        "graphify_skill_incompatible", f"Unsupported Graphify agents skill: {reason}."
    )


def verify(skill: Path, version: str, commit: str) -> None:
    if (version, commit) != (AGENTS_VERSION, AGENTS_COMMIT):
        raise reject("release and Git commit have not been reviewed for project binding")
    files = set()
    for path in skill.rglob("*"):
        name = path.relative_to(skill).as_posix()
        if path.is_symlink() or path.is_junction() or (not path.is_file() and name != "references"):
            raise reject(f"unexpected catalog entry {name}")
        if path.is_file():
            files.add(name)
            if CATALOG.get(name) != hashlib.sha256(path.read_bytes()).hexdigest():
                raise reject(f"upstream contents changed at {name}")
    if missing := CATALOG.keys() - files:
        raise reject(f"catalog is missing {', '.join(sorted(missing))}")


def section(document: str, start: str, end: str, replacement: str = "") -> str:
    first = document.index(start)
    last = document.index(end, first)
    return document[:first] + replacement + document[last:]


def bind_main(document: str) -> str:
    document = document.replace(
        "**Fast path — existing graph:**", SETUP + "**Fast path — existing graph:**"
    )
    document = section(
        document,
        "### Step 1 - Ensure graphify is installed",
        "### Step 2 - Detect files",
        STEP_ONE,
    )
    document = section(
        document,
        "## Interpreter guard for subcommands",
        "## For --update and --cluster-only",
    )
    return (
        document.replace(
            "If the `graphify query` CLI is unavailable, fall back to an inline NetworkX traversal of `graphify-out/graph.json`. ",
            "If the project CLI fails, report its error and stop. ",
        )
        .replace("the NetworkX fallback, ", "")
        .replace(
            "(`pip install 'graphifyy[gemini]'`)",
            "(requires the project Graphify Gemini extra)",
        )
    )


def bind_query(document: str) -> str:
    document = re.sub(r"(?ms)^If the CLI is unavailable,.*?^```\n\n", "", document)
    return (
        document.replace(
            "These flows use the `graphify query` CLI when it is available and fall back to an inline NetworkX traversal otherwise.",
            "Use the project Graphify CLI for traversal. Report its error and stop if it fails.",
        )
        .replace(
            " inside the binary, and the inline fallback below matches the same way",
            " inside the binary",
        )
        .replace("Prefer the CLI when it is installed:", "Run the project CLI:")
        .replace("Prefer the CLI when installed:", "Run the project CLI:")
        .replace(
            "Replace `QUESTION` with the **expanded** query string, `MODE` with `bfs` or `dfs`, and `BUDGET` with the token budget (default `2000`, or whatever `--budget N` specifies).",
            "Replace `QUESTION` with the **expanded** query string. Select DFS with `--dfs` and set a budget with `--budget N`.",
        )
    )


def bind_exports(document: str) -> str:
    start = "To configure in Claude Desktop, add to `claude_desktop_config.json`."
    document = section(
        document,
        start,
        "```json",
        "To configure in Claude Desktop, add to `claude_desktop_config.json`. Set `command` to the "
        "absolute `GRAPHIFY_PYTHON` value from project command setup.\n",
    )
    return document.replace(
        "<absolute path from: cat graphify-out/.graphify_python>",
        "<absolute GRAPHIFY_PYTHON>",
    ).replace('["-m", "graphify.serve",', '["-I", "-B", "-m", "graphify.serve",')


def bind_hooks(document: str) -> str:
    return (
        document.split("## For native AGENTS.md integration", 1)[0]
        + """## For native AGENTS.md integration

Factory Install manages the project skill links. Make any requested change to the
project's `AGENTS.md` explicitly and leave its existing Graphify settings intact.
"""
    )


def bind_commands(document: str) -> str:
    document = document.replace(f"{PYTHON} -m graphify ", '"$GRAPHIFY_CLI" ')
    document = document.replace(PYTHON, '"$GRAPHIFY_PYTHON" -I -B')
    return CLI.sub(r'\1"$GRAPHIFY_CLI" ', document)


def bind(stage: Path, version: str, commit: str, shared: Path | None = None) -> None:
    skill = skill_directory(stage)
    verify(skill, version, commit)
    transforms = {
        "SKILL.md": bind_main,
        "references/query.md": bind_query,
        "references/exports.md": bind_exports,
        "references/hooks.md": bind_hooks,
    }
    for name in CATALOG:
        if not name.endswith(".md"):
            continue
        path = skill / name
        original = path.read_bytes().decode("utf-8")
        transform = transforms.get(name)
        bound = bind_commands(transform(original) if transform else original)
        bound = bound.replace(
            "`pip install 'graphifyy[video]'`", "the project Graphify video extra"
        )
        if bound != original:
            path.write_bytes(bound.encode("utf-8"))
    if shared is not None:
        protect_launchers(stage, shared)
    write_project_env(stage, shared)


def write_project_env(stage: Path, shared: Path | None = None) -> None:
    scripts = skill_directory(stage) / "scripts"
    scripts.mkdir()
    cli = launcher_path(stage).relative_to(stage).as_posix()
    interpreter = python_path(stage) if shared is None else shared_python_path(stage)
    python = interpreter.relative_to(stage).as_posix()
    verify_sh = verify_ps = ""
    if shared is None:
        bash_install = '"${GRAPHIFY_PROJECT%/}/.factory/integrations/graphify/installed"'
        powershell_install = (
            "Join-Path $GRAPHIFY_PROJECT '.factory/integrations/graphify/installed'"
        )
    else:
        bash_install = shlex.quote(shared.as_posix())
        powershell_install = "'" + str(shared).replace("'", "''") + "'"
        factory = shared.parents[2] / "bin/factory"
        verify_sh = (
            shlex.quote(str(factory))
            + ' project --workspace "$GRAPHIFY_PROJECT" skill "$GRAPHIFY_SKILL_FILE" || return 1'
        )
        factory_ps = str(factory).replace("'", "''")
        verify_ps = (
            f"& '{factory_ps}' project --workspace $GRAPHIFY_PROJECT skill $discovery\n"
            "if ($LASTEXITCODE -ne 0) { throw 'Unowned Graphify discovery link.' }"
        )
    templates = (
        (
            "project-env.sh",
            PROJECT_ENV.replace("@INSTALL_SH@", bash_install).replace("@VERIFY_SH@", verify_sh),
        ),
        (
            "project-env.ps1",
            PROJECT_ENV_POWERSHELL.replace("@INSTALL_PS@", powershell_install).replace(
                "@VERIFY_PS@", verify_ps
            ),
        ),
    )
    for filename, template in templates:
        (scripts / filename).write_bytes(
            template.replace("@CLI_PATH@", cli).replace("@PYTHON_PATH@", python).encode("utf-8")
        )


def main() -> None:
    bind(
        Path(os.environ["FACTORY_STAGE_DIR"]),
        os.environ["FACTORY_SOURCE_VERSION"].removeprefix("v"),
        os.environ["FACTORY_SOURCE_COMMIT"],
        Path(os.environ["FACTORY_INSTALL_DIR"])
        if os.environ.get("FACTORY_SHARED_COMPONENT")
        else None,
    )


if __name__ == "__main__":
    try:
        main()
    except (OSError, IntegrationError) as exc:
        raise SystemExit(str(exc)) from None
