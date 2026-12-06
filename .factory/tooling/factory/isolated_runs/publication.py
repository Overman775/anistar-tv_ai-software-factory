"""Deliver a verified archived result exactly to the requested destination."""

from pathlib import Path

from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.contracts import BranchDelivery, Delivery, PullRequestDelivery
from factory.isolated_runs.delivery import deliver_branch, deliver_pr, remote_destination
from factory.isolated_runs.git_archive import restore_git_archive
from factory.isolated_runs.history import checked_archive
from factory.isolated_runs.project import MEMORY
from factory.runtime.workflow_core import lock, relative, require


def publish_result(
    root: Path, run_id: str, delivery: Delivery, *, automatic: bool = False
) -> dict[str, str] | None:
    registry = Registry(root)
    run = registry.get(run_id)
    with lock(relative(root, f"{MEMORY}/{run.id}/delivery.lock"), wait=True):
        run = registry.get(run.id)
        if automatic and (run.requested_delivery_done or run.delivery_error is not None):
            return None
        require(run.finished_at is not None and run.archive, "Run has no finished archive")
        assert run.archive is not None
        target = None
        destination = None
        if isinstance(delivery, PullRequestDelivery):
            target = delivery.base or registry.inferred_pr_base(run)
            require(target, "Specify --base for a run without an unambiguous source branch")
            require(
                run.pr_recipient is not None or not automatic,
                "Confirm the original GitHub remote with an explicit runs pr request",
            )
            destination = remote_destination(root, delivery.remote)
            if run.pr_recipient is not None:
                require(
                    run.pr_recipient == destination.recipient,
                    "Restore the original GitHub remote before publishing this run",
                )

        with checked_archive(relative(root, run.archive), run.id, run=run) as (archive, copy):
            require(archive.git and archive.git.accepted_sha, "Run has no accepted result")
            assert archive.git is not None and archive.git.accepted_sha is not None
            sha = restore_git_archive(root, run.id, copy, archive.git)
        requested = run.request.delivery
        if isinstance(delivery, BranchDelivery):
            key = f"branch:{delivery.branch}"
            value = deliver_branch(root, sha, delivery.branch)
            matches_request = delivery == requested
        else:
            assert target is not None and destination is not None
            if run.pr_recipient is None:
                registry.change(
                    run.id,
                    lambda current: current.model_copy(
                        update={"pr_recipient": destination.recipient}
                    ),
                )
            key = f"pr:{delivery.remote}:{target}"
            value = deliver_pr(root, run.id, sha, target, destination)
            matches_request = (
                isinstance(requested, PullRequestDelivery)
                and requested.remote == delivery.remote
                and requested.base in (None, target)
            )
        registry.change(
            run.id,
            lambda current: current.model_copy(
                update={
                    "deliveries": {**current.deliveries, key: value},
                    "delivery_error": None if matches_request else current.delivery_error,
                    "requested_delivery_done": current.requested_delivery_done or matches_request,
                }
            ),
        )
        return {"run_id": run.id, "accepted_sha": sha, "delivery": value}
