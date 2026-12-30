"""Hash the owned factory delivery without runtime state or local installations."""

import hashlib
from pathlib import Path

from factory import file_reader


def component_local_entry(name: str) -> bool:
    folded = name.casefold()
    return folded in {"installed", ".maintenance.lock", ".skill-links.json"} or folded.startswith(
        (".backup-", ".transaction-")
    )


def source_digest(root: Path, *, exclude_root: frozenset[str] = frozenset()) -> str:
    digest = hashlib.sha256()
    files: list[Path] = []
    for directory, dirs, names in root.walk():
        if directory == root:
            dirs[:] = [name for name in dirs if name not in exclude_root]
            names = [name for name in names if name not in exclude_root]
        dirs[:] = [
            name
            for name in dirs
            if name not in {".venv", ".python"}
            and not (directory == root and name == "diagnostics")
        ]
        parts = directory.relative_to(root).parts
        if len(parts) == 2 and parts[0] == "integrations":
            dirs[:] = [name for name in dirs if not component_local_entry(name)]
            names = [name for name in names if not component_local_entry(name)]
        elif parts == ("memory",):
            dirs[:] = [d for d in dirs if d == "lessons"]
            names = []
        elif parts == ("memory", "lessons"):
            dirs[:] = [d for d in dirs if d in {"project", "factory"}]
            names = []
        elif parts[:2] == ("memory", "lessons"):
            dirs.clear()
            names = [n for n in names if n == ".gitkeep" or n.endswith(".md")]
        files.extend(directory / name for name in names)
    for file in sorted(files):
        parts = file.relative_to(root).parts
        if {
            ".venv",
            ".ocr",
            ".python",
            ".venv.setup.lock",
            "__pycache__",
            ".mypy_cache",
            ".ruff_cache",
            ".pytest_cache",
            ".DS_Store",
            "htmlcov",
        }.intersection(parts):
            continue
        if (
            parts == (".env",)
            or file.name.startswith(".coverage")
            or file.suffix in {".pyc", ".pyo"}
        ):
            continue
        if not file.is_file() and not file.is_symlink():
            continue
        digest.update(str(file.relative_to(root)).encode())
        digest.update(b"\0")
        digest.update(
            str(file.readlink()).encode() if file.is_symlink() else file_reader.read_bytes(file)
        )
        digest.update(b"\0")
    return digest.hexdigest()
