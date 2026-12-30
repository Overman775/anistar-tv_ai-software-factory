from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import pytest

from factory.isolated_runs.delivery import DeliveryError, _deliver_pr, _PullRequest

HEAD = "factory/isolated/one"
BASE = "main"
ACCEPTED = "a" * 40
URL = "https://github.example/owner/project/pull/42"
OTHER_URL = "https://github.example/owner/project/pull/99"


@dataclass
class RecordingDelivery:
    listings: deque[list[_PullRequest]]
    create_error: str | None = None
    actions: list[str] = field(default_factory=list)

    def list_requests(self) -> list[_PullRequest]:
        self.actions.append("list")
        return self.listings.popleft()

    def publish_head(self) -> None:
        self.actions.append("push")

    def create_request(self) -> str | None:
        self.actions.append("create")
        return self.create_error


def _deliver(operations: RecordingDelivery) -> str:
    return _deliver_pr(
        HEAD,
        BASE,
        ACCEPTED,
        list_requests=operations.list_requests,
        publish_head=operations.publish_head,
        create_request=operations.create_request,
    )


def _receipt(
    *,
    head: str = HEAD,
    base: str = BASE,
    sha: str = ACCEPTED,
    cross_repository: bool = False,
    url: str = URL,
) -> _PullRequest:
    return _PullRequest(
        headRefName=head,
        baseRefName=base,
        headRefOid=sha,
        isCrossRepository=cross_repository,
        url=url,
    )


@pytest.mark.level("unit")
def test_matching_receipt_returns_without_publishing() -> None:
    operations = RecordingDelivery(deque([[_receipt()]]))

    assert _deliver(operations) == URL
    assert operations.actions == ["list"]


@pytest.mark.level("unit")
def test_lost_create_response_reconciles_and_retry_only_lists() -> None:
    operations = RecordingDelivery(
        deque([[], [_receipt()], [_receipt()]]), create_error="lost response"
    )

    assert _deliver(operations) == URL
    assert operations.actions == ["list", "push", "create", "list"]
    assert _deliver(operations) == URL
    assert operations.actions == ["list", "push", "create", "list", "list"]


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("head", "base", "cross_repository"),
    [
        pytest.param("factory/isolated/two", BASE, False, id="different-head"),
        pytest.param(HEAD, "develop", False, id="different-base"),
        pytest.param(HEAD, BASE, True, id="fork"),
    ],
)
def test_unrelated_receipt_does_not_prevent_delivery(
    head: str, base: str, cross_repository: bool
) -> None:
    unrelated = _receipt(head=head, base=base, cross_repository=cross_repository, url=OTHER_URL)
    operations = RecordingDelivery(deque([[unrelated], [unrelated, _receipt()]]))

    assert _deliver(operations) == URL
    assert operations.actions == ["list", "push", "create", "list"]


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    "has_exact_match",
    [pytest.param(False, id="wrong-sha"), pytest.param(True, id="ambiguous-with-matching-sha")],
)
def test_conflicting_identity_refuses_without_publishing(has_exact_match: bool) -> None:
    receipts = [_receipt(sha="b" * 40, url=OTHER_URL)]
    if has_exact_match:
        receipts.append(_receipt())
    operations = RecordingDelivery(deque([receipts]))

    with pytest.raises(DeliveryError, match="ambiguous identity or a different head"):
        _deliver(operations)
    assert operations.actions == ["list"]


@pytest.mark.level("unit")
@pytest.mark.parametrize(
    ("create_error", "message"),
    [
        pytest.param("lost response", "lost response", id="create-failed"),
        pytest.param(None, "GitHub did not return the created pull request", id="create-succeeded"),
    ],
)
def test_delivery_fails_if_follow_up_listing_contains_no_receipt(
    create_error: str | None, message: str
) -> None:
    operations = RecordingDelivery(deque([[], []]), create_error=create_error)

    with pytest.raises(DeliveryError, match=f"^{message}$"):
        _deliver(operations)
    assert operations.actions == ["list", "push", "create", "list"]
