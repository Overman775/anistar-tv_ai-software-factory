"""Locations owned by this installed factory bundle."""

from collections.abc import Iterator
from pathlib import Path
from stat import S_ISREG

TOOLING_ROOT = Path(__file__).resolve().parents[1]
FACTORY_ROOT = TOOLING_ROOT.parent
TOOLS = TOOLING_ROOT
BIN = TOOLING_ROOT / "bin"
PACKAGE = TOOLING_ROOT / "factory"
TESTS = TOOLING_ROOT / "tests"

MEMORY = ".factory/memory"
ISOLATED_RUN_MEMORY = f"{MEMORY}/isolated-runs"

# Container locations shared by Control and the receiver.
WORKSPACE = "/workspace"
SCRATCH = "/factory-run"
RUNTIME = "/factory-runtime"
RUNTIME_PYTHON = "/opt/factory-runtime/bin/python"
DOCKER_REVIEW_TOOLS = "/run/overfactory-review"

# Relative locations inside the launcher-selected personal installation.
LOCAL_ENGINE = "engine"
LOCAL_METHOD = Path("factories") / "current"
LOCAL_PROJECTS = "projects"


def package_modules(package: Path) -> Iterator[Path]:
    """Walk the complete Python package. An unreadable directory cannot count as empty."""
    if package.is_symlink() or package.is_junction():
        raise ValueError(f"Linked tooling directory: {package}")
    for path in package.iterdir():
        if "\\" in path.name:
            raise ValueError(f"Noncanonical tooling path: {path}")
        if path.info.is_dir():
            yield from package_modules(path)
        elif path.suffix == ".py":
            yield _code_file(path)


def _code_file(path: Path) -> Path:
    try:
        source = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        raise ValueError(f"Missing factory dependency: {path}") from None
    if not S_ISREG(source.st_mode) or source.st_nlink != 1:
        raise ValueError(f"Expected a single, regular tooling file: {path}")
    return path


ENGINE_RUNTIME_FILES = ("bootstrap.py", "bin/cli", "bin/cli.cmd", "requirements.txt")


def engine_files(engine: Path) -> set[Path]:
    launchers = engine / "bin"
    if launchers.is_symlink() or launchers.is_junction():
        raise ValueError(f"Linked tooling directory: {launchers}")
    return {
        *package_modules(engine / "factory"),
        *(_code_file(engine / name) for name in ENGINE_RUNTIME_FILES),
    }
