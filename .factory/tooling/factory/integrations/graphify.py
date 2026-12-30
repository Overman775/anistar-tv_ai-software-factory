"""Install a relocatable Graphify environment with its pinned skill directory."""

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from factory.integrations.contracts import Backend, Card, Edit, IntegrationError, Source
from factory.integrations.sources import fetch, git_check, git_stage, latest, tags
from factory.ocr import isolated_environment

PYPI = "https://pypi.org"
PACKAGE = "graphifyy"
REPOSITORY = "https://github.com/Graphify-Labs/graphify"
AGENTS_SKILL_PATH = "skills/graphify"
AGENTS_VERSION = "0.9.125"
AGENTS_COMMIT = "9d5aaf128f36a4b58fdff617434b3fb114dbbd19"
ENVIRONMENT = "venv"
EXCLUSIONS = (
    b"/.factory/integrations/*/installed/",
    b"/.agents/skills/graphify",
    b"/.claude/skills/graphify",
)
POSIX_LAUNCHER = """#!/bin/sh
unset PYTHONPATH PYTHONHOME
export PYTHONDONTWRITEBYTECODE=1 GRAPHIFY_NO_AUTO_REFRESH=1
exec "${0%/*}/../venv/bin/graphify" "$@"
"""
WINDOWS_LAUNCHER = r"""@echo off
setlocal
set "PYTHONPATH="
set "PYTHONHOME="
set "PYTHONDONTWRITEBYTECODE=1"
set "GRAPHIFY_NO_AUTO_REFRESH=1"
"%~dp0..\venv\Scripts\graphify.exe" %*
"""


def skill_directory(installed: Path) -> Path:
    return installed / "skill"


def python_path(installed: Path) -> Path:
    executable = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return installed / ENVIRONMENT / executable


def launcher_path(installed: Path) -> Path:
    return installed / "bin" / ("graphify.cmd" if os.name == "nt" else "graphify")


def shared_python_path(installed: Path) -> Path:
    return installed / "bin/python"


def protect_launchers(stage: Path, shared: Path) -> None:
    if os.name != "posix":
        raise IntegrationError(
            "graphify_platform", "Shared Graphify requires a POSIX installation."
        )
    home = shared.parents[2]
    python = home / ".venv/bin/python"
    engine = home / "engine"
    program = (
        "from pathlib import Path; import sys; sys.path.insert(0, sys.argv[1]); "
        "from factory.maintenance import exec_graphify; "
        "exec_graphify(Path(sys.argv[2]), sys.argv[3], sys.argv[4:])"
    )
    for target, launcher in (
        ("graphify", launcher_path(stage)),
        ("python", shared_python_path(stage)),
    ):
        call = shlex.join([str(python), "-I", "-B", "-c", program, str(engine), str(home), target])
        launcher.write_text(
            "#!/bin/sh\nunset PYTHONPATH PYTHONHOME\n"
            "export PYTHONDONTWRITEBYTECODE=1 GRAPHIFY_NO_AUTO_REFRESH=1\n"
            f'exec {call} "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o755)


def validate(card: Card) -> str:
    source = card.source
    if source.package != PACKAGE or not (
        source.version and source.repository and source.commit and card.skill
    ):
        raise IntegrationError(
            "integration_card",
            "Graphify requires source.package graphifyy, a release, a Git commit and skill.path.",
        )
    return source.version.removeprefix("v")


def validate_hook_install(card: Card) -> None:
    version = validate(card)
    assert card.skill is not None
    if card.skill.path != AGENTS_SKILL_PATH:
        raise IntegrationError(
            "graphify_skill_path",
            f"Graphify install hook requires skill.path {AGENTS_SKILL_PATH!r}, got {card.skill.path!r}.",
        )
    if card.source.repository != REPOSITORY:
        raise IntegrationError(
            "graphify_source", f"Graphify install hook requires source.repository {REPOSITORY}."
        )
    if (version, card.source.commit) != (AGENTS_VERSION, AGENTS_COMMIT):
        raise IntegrationError(
            "graphify_source",
            f"Graphify install hook supports the reviewed release {AGENTS_VERSION}@{AGENTS_COMMIT}.",
        )


def run(arguments: list[str], directory: Path, environment: dict[str, str], operation: str) -> str:
    try:
        result = subprocess.run(
            arguments,
            cwd=directory,
            env=environment,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IntegrationError("graphify_command", f"Graphify {operation} failed: {exc}.") from None
    if result.returncode:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise IntegrationError("graphify_command", f"Graphify {operation} failed: {detail}")
    return result.stdout.strip()


def stage(root: Path, pinned: Card, card: Card, destination: Path) -> tuple[Edit, ...]:
    version = validate(card)
    skill = skill_directory(destination)
    skill.mkdir()
    git_card = card.model_copy(update={"source": card.source.model_copy(update={"package": None})})
    git_stage(root, pinned, git_card, skill)
    with TemporaryDirectory(prefix="factory-graphify-") as directory:
        install_runtime(destination, version, Path(directory))
    return ()


def install_runtime(destination: Path, version: str, home: Path) -> None:
    environment = isolated_environment(home)
    uv = shutil.which("uv", path=environment["PATH"])
    if not uv:
        raise IntegrationError("graphify_prerequisite", "Graphify requires uv on PATH.")
    run(
        [
            uv,
            "--no-config",
            "venv",
            "--no-project",
            "--no-python-downloads",
            "--relocatable",
            "--python",
            sys.executable,
            str(destination / ENVIRONMENT),
        ],
        home,
        environment,
        "environment creation",
    )
    run(
        [
            uv,
            "--no-config",
            "pip",
            "install",
            "--no-python-downloads",
            "--no-build",
            "--link-mode",
            "copy",
            "--default-index",
            f"{PYPI}/simple",
            "--python",
            str(python_path(destination)),
            f"{PACKAGE}=={version}",
        ],
        home,
        environment,
        "installation",
    )
    launcher = launcher_path(destination)
    launcher.parent.mkdir()
    launcher.write_text(WINDOWS_LAUNCHER if os.name == "nt" else POSIX_LAUNCHER, encoding="utf-8")
    launcher.chmod(0o755)


def check(root: Path, card: Card, installed: Path) -> dict[str, str]:
    expected = validate(card)
    skill = skill_directory(installed)
    git_check(root, card, skill)
    cli = launcher_path(installed)
    python = python_path(installed)
    raw_cli = python.with_name("graphify.exe" if os.name == "nt" else "graphify")
    with TemporaryDirectory(prefix="factory-graphify-check-") as directory:
        home = Path(directory)
        environment = isolated_environment(home)
        environment.update(PYTHONDONTWRITEBYTECODE="1", GRAPHIFY_NO_AUTO_REFRESH="1")
        # Maintenance validates the runtime while it already owns component admission.
        version = run([str(raw_cli), "--version"], home, environment, "--version")
        identity = run(
            [
                str(python),
                "-I",
                "-B",
                "-c",
                "import graphify, json, sys; from importlib.metadata import version; "
                "print(json.dumps([sys.executable, sys.prefix, version('graphifyy')]))",
            ],
            home,
            environment,
            "Python import",
        )
    if version != f"graphify {expected}" or json.loads(identity) != [
        str(python),
        str(installed / ENVIRONMENT),
        expected,
    ]:
        raise IntegrationError(
            "graphify_version",
            f"Graphify at {cli} and Python at {python} do not both report project release {expected}.",
        )
    return {
        "path": str(cli),
        "python": str(python),
        "version": expected,
        "skill": str(skill / "SKILL.md"),
    }


def available(source: Source) -> Source | None:
    assert source.repository
    inventory: object = json.loads(fetch(f"{PYPI}/pypi/{PACKAGE}/json"))
    releases = inventory.get("releases") if isinstance(inventory, dict) else None
    if not isinstance(releases, dict):
        raise IntegrationError("integration_source", "Cannot read Graphify releases from PyPI.")
    versions = set()
    for version, files in releases.items():
        if not isinstance(files, list) or not all(
            isinstance(file, dict) and isinstance(file.get("yanked"), bool) for file in files
        ):
            raise IntegrationError(
                "integration_source", "Cannot read Graphify release files from PyPI."
            )
        if any(not file["yanked"] for file in files):
            versions.add(version)
    return latest(
        source,
        {
            version.removeprefix("v"): commit
            for version, commit in tags(source.repository).items()
            if version.removeprefix("v") in versions
        },
    )


def migrate(root: Path) -> tuple[Edit, ...]:
    path = root / ".graphifyignore"
    if path.is_symlink() or path.is_junction():
        raise IntegrationError(
            "integration_path", f"Expected project-local Graphify rules at {path}."
        )
    previous = path.read_bytes() if path.exists() else None
    old = previous or b""
    lines = old.splitlines()
    missing = [line for line in EXCLUSIONS if line not in lines]
    if not missing:
        return ()
    ending = b"\r\n" if b"\r\n" in old else b"\n"
    separator = ending if old and not old.endswith(ending) else b""
    updated = (
        old
        + separator
        + ending.join([b"# Factory integration copies and Graphify skill links", *missing, b""])
    )
    return (Edit(path, updated, "Factory integration exclusions", expected=previous),)


GRAPHIFY = Backend(
    stage,
    check,
    migrate=migrate,
    available=available,
    skill_directory=skill_directory,
    validate_hook_install=validate_hook_install,
)
