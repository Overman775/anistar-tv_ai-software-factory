"""Check PR base inference with controlled branch histories."""

from collections.abc import Iterator

import pytest

from factory.isolated_runs.pr_base import infer_pr_base


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("source", "predecessors", "expected", "expected_reads"),
    [
        pytest.param("main", (), "main", 0, id="independent"),
        pytest.param("main", ("main",), "main", 1, id="matching-parent"),
        pytest.param("main", ("main", "main"), "main", 2, id="matching-grandparent"),
        pytest.param("main", (None,), None, 1, id="unknown-parent"),
        pytest.param("main", ("main", "develop"), None, 2, id="different-grandparent"),
        pytest.param("main", ("develop", "main"), None, 1, id="stop-at-different-parent"),
        pytest.param(None, ("main",), None, 0, id="unknown-source"),
    ],
)
def test_infer_pr_base(
    source: str | None,
    predecessors: tuple[str | None, ...],
    expected: str | None,
    expected_reads: int,
) -> None:
    reads: list[str | None] = []

    def observed_branches() -> Iterator[str | None]:
        for branch in predecessors:
            reads.append(branch)
            yield branch

    assert infer_pr_base(source, observed_branches()) == expected
    assert len(reads) == expected_reads
