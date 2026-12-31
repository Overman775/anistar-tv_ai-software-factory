"""The task header shared by Decompose cards and standalone implementation intake."""

import re


def task_header(text: str, *required: str) -> dict[str, str]:
    """Read one field per label, ignoring examples in the body."""
    header = re.split(r"(?m)^## ", text, maxsplit=1)[0]
    result = {}
    for label, value in re.findall(r"(?m)^-[^\S\n]+\*\*([^*\n]+):\*\*(.*)$", header):
        if label in result:
            raise ValueError(f"Duplicate Decompose task field: {label}")
        result[label] = value.strip()
    for label in required:
        if not result.get(label):
            raise ValueError(f"Decompose task needs exactly one {label} field")
    return result


def identifiers(value: str) -> list[str]:
    if value in {"—", "-", "none"}:
        return []
    return [item.strip().strip("`") for item in value.split(",")]
