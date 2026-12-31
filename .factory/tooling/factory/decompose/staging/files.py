"""Canonical inventory and path rules for delivered task files."""

import re
import tempfile
from pathlib import Path, PureWindowsPath


def reject_symlink_ancestors(path: Path) -> None:
    """Check all user-controlled components, excluding the host temp prefix."""
    absolute = path if path.is_absolute() else Path.cwd() / path
    if ".." in absolute.parts:
        raise ValueError("Parent traversal in projection path")
    temp_root = Path(tempfile.gettempdir())
    if absolute.is_relative_to(temp_root):
        base, parts = temp_root.resolve(), absolute.relative_to(temp_root).parts
    else:
        base, parts = Path(absolute.anchor), absolute.parts[1:]
    for part in parts:
        base = base / part
        if base.is_symlink():
            raise ValueError("Symlink in projection path")


def staged_files(root: Path) -> list[Path]:
    """One inventory for both the Done Signal and the graph, including hidden directories."""

    def fail(error: OSError) -> None:
        raise error

    reject_symlink_ancestors(root)
    files = []
    for directory, _, names in root.walk(on_error=fail):
        for name in names:
            path = directory / name
            if path.is_symlink() or not path.is_file():
                raise ValueError("Staging contains an unsafe entry")
            files.append(path)
    return sorted(files, key=str)


def valid_markdown_name(name: str) -> bool:
    return re.fullmatch(r"[^/\\\x00]+\.md", name) is not None and not PureWindowsPath(name).drive
