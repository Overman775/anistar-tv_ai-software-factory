"""Deliver a verified archived result exactly to the requested destination."""

from pathlib import Path

from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.contracts import BranchDelivery, Delivery
from factory.isolated_runs.delivery import deliver_branch, deliver_pr
from factory.isolated_runs.git_archive import restore_git_archive
from factory.isolated_runs.history import verify
from factory.isolated_runs.project import MEMORY
from factory.runtime.workflow_core import lock, relative, require


def publish_result(root: Path, run_id: str, delivery: Delivery) -> dict[str, str]:
    registry = Registry(root)
    run = registry.get(run_id)
    with lock(relative(root, f"{MEMORY}/{run.id}/delivery.lock"), wait=True):
        run = registry.get(run.id)
        require(run.finished_at is not None and run.archive, "Run has no finished archive")
        assert run.archive is not None
        archive = verify(root, run)
        require(archive.git and archive.git.accepted_sha, "Run has no accepted result")
        assert archive.git is not None and archive.git.accepted_sha is not None
        sha = restore_git_archive(root, run.id, relative(root, run.archive), archive.git)
        if isinstance(delivery, BranchDelivery):
            key = f"branch:{delivery.branch}"
            value = deliver_branch(root, sha, delivery.branch)
        else:
            target = delivery.base or run.source_branch
            require(target, "Specify --base for a run submitted from a detached checkout")
            assert target is not None
            key = f"pr:{delivery.remote}:{target}"
            value = deliver_pr(root, run.id, sha, target, remote=delivery.remote)
        registry.change(
            run.id,
            lambda current: current.model_copy(
                update={
                    "deliveries": {**current.deliveries, key: value},
                    "delivery_error": None,
                    "requested_delivery_done": (
                        current.requested_delivery_done or delivery == current.request.delivery
                    ),
                }
            ),
        )
        return {"run_id": run.id, "accepted_sha": sha, "delivery": value}
