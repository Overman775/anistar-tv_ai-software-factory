"""Use Git's LF-based coordinates for pinned source and patch text."""

from io import StringIO


def source_lines(text: str) -> list[str]:
    return [line.removesuffix("\n") for line in StringIO(text)]
