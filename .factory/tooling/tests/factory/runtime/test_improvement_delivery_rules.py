"""Check publication eligibility and preflight errors without a checkout."""

from collections.abc import Callable
from subprocess import TimeoutExpired
from typing import Never

import pytest

from factory.processes import improvement_delivery as delivery
from factory.runtime.workflow_core import Invalid

OWNER_REPO = "fixture/AniStar"
BASE = "a" * 40
BRANCH = "main"


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("allow_pr", "base", "branch", "fetch", "push", "expected"),
    [
        pytest.param(True, BASE, BRANCH, OWNER_REPO, OWNER_REPO, True, id="eligible"),
        pytest.param(False, BASE, BRANCH, OWNER_REPO, OWNER_REPO, False, id="no-consent"),
        pytest.param(True, None, BRANCH, OWNER_REPO, OWNER_REPO, False, id="no-base"),
        pytest.param(True, BASE, None, OWNER_REPO, OWNER_REPO, False, id="no-branch"),
        pytest.param(True, BASE, BRANCH, OWNER_REPO, None, False, id="no-effective-push"),
        pytest.param(True, BASE, BRANCH, OWNER_REPO, "fixture/Lab", False, id="different-push"),
        pytest.param(True, BASE, BRANCH, None, OWNER_REPO, False, id="no-fetch"),
        pytest.param(True, BASE, BRANCH, None, None, False, id="no-origin"),
        pytest.param(True, BASE, BRANCH, OWNER_REPO, "FIXTURE/anistar", True, id="casefold"),
        pytest.param(True, "", BRANCH, OWNER_REPO, OWNER_REPO, False, id="empty-base"),
        pytest.param(True, BASE, "", OWNER_REPO, OWNER_REPO, False, id="empty-branch"),
        pytest.param(True, BASE, BRANCH, "", "", False, id="empty-origin"),
    ],
)
def test_publication_eligibility(
    allow_pr: bool,
    base: str | None,
    branch: str | None,
    fetch: str | None,
    push: str | None,
    expected: bool,
) -> None:
    assert (
        delivery._publication_eligible(
            allow_pr=allow_pr, base=base, branch=branch, fetch=fetch, push=push
        )
        is expected
    )


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("remote", "expected"),
    [
        ("https://github.com/fixture/AniStar.git", OWNER_REPO),
        ("https://github.com:443/fixture/AniStar", OWNER_REPO),
        ("ssh://git@github.com:22/fixture/AniStar.git", OWNER_REPO),
        ("git@github.com:fixture/AniStar.git", OWNER_REPO),
        ("https://github.com.example.invalid/fixture/AniStar.git", None),
        ("https://user@github.com/fixture/AniStar.git", None),
        ("ssh://deploy@github.com/fixture/AniStar.git", None),
        ("ssh://git:password@github.com/fixture/AniStar.git", None),
        ("https://github.com:444/fixture/AniStar.git", None),
        ("https://github.com:not-a-port/fixture/AniStar.git", None),
        ("https://github.com/fixture/AniStar.git?other=repo", None),
        ("https://github.com/fixture/AniStar.git#fragment", None),
        ("git@github.com:fixture/AniStar.git/extra", None),
        (None, None),
    ],
)
def test_github_remote_identity(remote: str | None, expected: str | None) -> None:
    assert delivery._github(remote) == expected


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(lambda: Invalid("remote rejected the request"), id="remote-error"),
        pytest.param(lambda: OSError("remote connection was lost"), id="connection-lost"),
        pytest.param(lambda: TimeoutExpired(["git", "ls-remote"], 90), id="timeout"),
    ],
)
@pytest.mark.parametrize(
    ("started", "expected", "message"),
    [
        (False, delivery.RemoteUnavailable, "Git remote read unavailable before publication"),
        (True, Invalid, "Git remote read failed; retry the same run to reconcile publication"),
    ],
    ids=["before-publication", "after-publication"],
)
def test_transport_failure_preserves_the_delivery_boundary(
    failure: Callable[[], Exception], started: bool, expected: type[Invalid], message: str
) -> None:
    cause = failure()

    def offline() -> Never:
        raise cause

    with pytest.raises(expected, match=message) as result:
        delivery._transport(offline, "Git remote read", started=started)

    assert type(result.value) is expected
    assert result.value.__cause__ is cause
