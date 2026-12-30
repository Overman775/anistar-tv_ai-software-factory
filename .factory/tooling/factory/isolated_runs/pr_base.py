"""Infer a PR base from the recorded source branches of a run's chain."""

from collections.abc import Iterable


def infer_pr_base(
    source_branch: str | None, predecessor_branches: Iterable[str | None]
) -> str | None:
    if source_branch is not None and all(
        branch == source_branch for branch in predecessor_branches
    ):
        return source_branch
    return None
