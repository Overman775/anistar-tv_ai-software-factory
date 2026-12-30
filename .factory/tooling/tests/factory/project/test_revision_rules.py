"""Review-policy CLI revision argument rules, on strings alone."""

import pytest

from factory.project.project import normalize_review_revision_argument

pytestmark = pytest.mark.level("unit")


@pytest.mark.parametrize("length", [40, 64])
@pytest.mark.parametrize("segment", ["abcdefab", "ABCDEFAB", "aBcDeFaB"])
def test_full_revision_normalizes_to_lowercase(length: int, segment: str) -> None:
    assert normalize_review_revision_argument(segment * (length // 8)) == "abcdefab" * (length // 8)


@pytest.mark.parametrize(
    "revision",
    [
        pytest.param("a" * 39, id="truncated-sha1"),
        pytest.param("a" * 41, id="oversized-sha1"),
        pytest.param("g" * 40, id="nonhex-sha1"),
        pytest.param("a" * 40 + "\n", id="trailing-newline-sha1"),
        pytest.param("a" * 63, id="truncated-sha256"),
        pytest.param("a" * 65, id="oversized-sha256"),
        pytest.param("g" * 64, id="nonhex-sha256"),
        pytest.param("a" * 64 + " ", id="trailing-space-sha256"),
        pytest.param("HEAD", id="symbolic-ref"),
    ],
)
def test_invalid_revision_is_rejected(revision: str) -> None:
    with pytest.raises(ValueError, match="^Project policy: full baseline commit SHA required$"):
        normalize_review_revision_argument(revision)
