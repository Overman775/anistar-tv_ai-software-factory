"""Deliver a verified retained result exactly to the authorized destination."""

import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from factory.contracts.runs import AppliedResult, ApplyCommand, CombinedCheckResult, ResultPreview
from factory.database.sqlite.adapter import storage_directory, storage_file
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs import apply_result as working
from factory.isolated_runs.archive_files import ReceiptGit, ResultReceipt
from factory.isolated_runs.contracts import (
    ApplyIntent,
    BranchDelivery,
    Delivery,
    DeliveryIntent,
    PullRequestDelivery,
    Run,
)
from factory.isolated_runs.delivery import (
    _branch_ref,
    deliver_branch,
    deliver_pr,
    remote_destination,
)
from factory.isolated_runs.history import ready_result
from factory.isolated_runs.project import MEMORY
from factory.isolated_runs.service import owner_apply_locations
from factory.isolated_runs.worktree_input import CheckoutIdentity, _directory, _git, _identity, _oid
from factory.locations import copy_grant, physical_checkout
from factory.project.initialize import require_trust
from factory.project.profile_io import bound_project_locations, load_installed_profile, safe_path
from factory.project.profile_rules import project_checks, registered_check
from factory.runtime.commands import verification
from factory.runtime.commands.boundary import run_project_process
from factory.runtime.workflow_core import (
    Invalid,
    atomic_json,
    digest,
    graph_identity,
    lock,
    require,
)


@dataclass(frozen=True)
class AcceptedResult:
    result_id: str
    ref: str
    accepted: str
    start_tree: str
    result_tree: str


def _accepted_receipt(root: Path, run: Run) -> tuple[ResultReceipt, ReceiptGit]:
    require(
        run.finished_at is not None and run.result_id is not None,
        "Run has no finished accepted result receipt",
    )
    receipt = ready_result(root, run.id, result_id=run.result_id)
    require(
        receipt is not None
        and receipt.result.outcome == "completed"
        and isinstance(receipt.git, ReceiptGit)
        and receipt.git.kind == "accepted"
        and receipt.result.accepted_sha == receipt.git.head,
        "Run has no accepted Git result",
    )
    assert receipt is not None and isinstance(receipt.git, ReceiptGit)
    if receipt.private_start is None:
        Registry(root).require_public_base(receipt.git.head)
    return receipt, receipt.git


def _worktree_result(run: Run, checkout: CheckoutIdentity) -> AcceptedResult:
    receipt, git = _accepted_receipt(Path(checkout.root), run)
    start_tree = _oid(_git(checkout, "rev-parse", "--verify", git.base + "^{tree}"))
    if receipt.private_start is not None:
        require(
            start_tree == receipt.private_start.start_tree,
            "The private start tree differs from the accepted receipt",
        )
    return AcceptedResult(
        receipt.result_id, f"refs/factory/runs/{run.id}/accepted", git.head, start_tree, git.tree
    )


def _original_checkout(run: Run, checkout: CheckoutIdentity) -> None:
    if run.private_input is not None:
        require(
            run.private_input.preview.checkout == checkout,
            "Result belongs to a different original checkout",
        )


def _original_source(run: Run, source: working.Source) -> None:
    branch = f"refs/heads/{run.source_branch}" if run.source_branch else None
    require(
        run.original_head == source.head and branch == source.branch,
        "Return to the original branch and HEAD before applying the result",
    )


def _preview_identity(
    run: Run,
    result: AcceptedResult,
    delta: working.Delta,
    src: working.Source,
    prepared: working.Prepared,
) -> str:
    return graph_identity(
        [
            run.id,
            result.result_id,
            result.ref,
            result.start_tree,
            result.result_tree,
            src.sha256,
            digest(delta.patch),
            {
                path: image.model_dump() if image else None
                for path, image in working.identities(prepared.before).items()
            },
            {
                path: image.model_dump() if image else None
                for path, image in working.identities(prepared.after).items()
            },
        ]
    )


def result_preview(root: Path, run_id: str) -> ResultPreview:
    run = Registry(root).get(run_id)
    require(
        run.finished_at is not None
        and run.result is not None
        and run.result.outcome == "completed",
        "Run has no accepted result",
    )
    assert run.result is not None
    if run.mode == "shared":
        _accepted_receipt(root, run)
        return ResultPreview(
            run_id=run.id,
            accepted_sha=run.result.accepted_sha,
            message="Shared result is already in the checkout",
        )
    require(run.mode == "worktree", "Owner apply is available for Worktree results")
    checkout = _identity(root)
    _original_checkout(run, checkout)
    result = _worktree_result(run, checkout)
    delta = working.contribution(checkout, result.start_tree, result.result_tree)
    diff, truncated = delta.preview()
    choices: tuple[Literal["keep", "apply", "branch"], ...] = (
        ("keep", "branch") if run.private_input is None else ("keep",)
    )
    token = None
    message = None
    intent = run.owner_apply
    if intent is not None:
        if not intent.confirmed:
            message = "Repeat the original apply request to reconcile its recorded intent"
    elif not delta.paths:
        message = "The accepted result has no changes to apply"
    else:
        try:
            owner_apply_locations(root)
            src = working.source(root)
            _original_source(run, src)
            with _directory(root) as directory:
                prepared = working.prepare(
                    src, delta, result.start_tree, result.result_tree, directory
                )
                require(
                    working.source(root) == src
                    and working.images(directory, delta.paths) == prepared.before,
                    "Owner checkout changed during the result preview",
                )
            token = _preview_identity(run, result, delta, src, prepared)
            choices = (*choices, "apply")
        except Invalid as exc:
            message = str(exc)
    return ResultPreview(
        run_id=run.id,
        accepted_sha=result.accepted,
        result_ref=result.ref,
        paths=delta.paths,
        diff=diff,
        diff_truncated=truncated,
        choices=choices,
        preview_sha256=token,
        apply_state=None if intent is None else "applied" if intent.confirmed else "pending",
        message=message,
    )


def _reply(
    run: Run,
    result: AcceptedResult,
    intent: ApplyIntent,
    paths: tuple[str, ...],
    message: str | None = None,
) -> AppliedResult:
    return AppliedResult(
        run_id=run.id,
        accepted_sha=result.accepted,
        result_ref=result.ref,
        key=intent.key,
        preview_sha256=intent.preview_sha256,
        state="applied" if intent.confirmed else "reconcile",
        paths=paths,
        combined_checks="required" if intent.confirmed else None,
        combined_sha256=intent.combined_sha256,
        message=message,
    )


def apply_worktree_result(root: Path, run_id: str, command: ApplyCommand) -> AppliedResult:
    locations = owner_apply_locations(root)
    registry = Registry(root)
    observed = registry.get(run_id)
    path = storage_file(root, f"{MEMORY}/{observed.id}/owner-apply.lock", control=True)
    # The lock proves this same request's previous writer has stopped, including after SIGKILL.
    with lock(path, wait=True), _directory(root) as directory:
        run = registry.get(run_id)
        require(run.mode == "worktree", "Owner apply is available for Worktree results")
        checkout = _identity(root)
        _original_checkout(run, checkout)
        info = os.fstat(directory)
        require(
            (info.st_dev, info.st_ino) == checkout.directory,
            "Owner checkout changed while opening",
        )
        result = _worktree_result(run, checkout)
        intent = run.owner_apply
        grant = copy_grant(locations, locations.workspace, f"owner-apply:{run.id}:{command.key}")
        prepared = None
        if intent is not None:
            require(
                command.key == intent.key and command.preview_sha256 == intent.preview_sha256,
                "This Worktree result already has another apply request",
            )
            require(intent.result_id == result.result_id, "The authorized result receipt changed")
            if intent.confirmed:
                grant.release()
                return _reply(run, result, intent, tuple(intent.after))
        else:
            src = working.source(root)
            _original_source(run, src)
            delta = working.contribution(checkout, result.start_tree, result.result_tree)
            require(delta.paths, "The accepted result has no changes to apply")
            prepared = working.prepare(src, delta, result.start_tree, result.result_tree, directory)
            require(
                _preview_identity(run, result, delta, src, prepared) == command.preview_sha256,
                "Stale result preview; request a new preview before applying",
            )
            intent = ApplyIntent(
                key=command.key,
                preview_sha256=command.preview_sha256,
                result_id=result.result_id,
                source_sha256=src.sha256,
                before=working.identities(prepared.before),
                after=working.identities(prepared.after),
            )
            registry.checkpoint_owner_apply(run.id, None, intent)
        if not grant.acquire():
            if not intent.started:
                registry.checkpoint_owner_apply(run.id, intent, None)
            raise Invalid("Physical checkout is in use or awaits reconciliation")

        paths = tuple(intent.after)
        try:
            grant.verify()
            src = working.source(root)
            require(src.sha256 == intent.source_sha256, "Owner HEAD, branch or index changed")
            current = working.identities(working.images(directory, paths))
            if current != intent.after:
                if current != intent.before:
                    unresolved = tuple(p for p in paths if current[p] != intent.after[p])
                    if intent.started:
                        return _reply(
                            run,
                            result,
                            intent,
                            unresolved,
                            "The apply is partial or working files changed; reconcile the listed paths",
                        )
                    raise Invalid("The owner checkout changed before writing")
                if prepared is None:
                    delta = working.contribution(checkout, result.start_tree, result.result_tree)
                    prepared = working.prepare(
                        src, delta, result.start_tree, result.result_tree, directory
                    )
                require(
                    working.identities(prepared.before) == intent.before
                    and working.identities(prepared.after) == intent.after,
                    "The authorized apply images changed",
                )
                if not intent.started:
                    started = intent.model_copy(update={"started": True})
                    registry.checkpoint_owner_apply(run.id, intent, started)
                    intent = started
                require(
                    _worktree_result(registry.get(run.id), checkout) == result,
                    "The authorized result changed before applying",
                )
                working.write_images(
                    directory, locations.workspace.git_dir.directory, prepared, src
                )
            else:
                require(intent.started, "The owner checkout changed before writing")

            require(
                working.source(root) == src
                and working.identities(working.images(directory, paths)) == intent.after,
                "Cannot prove the applied result and unchanged owner index",
            )
            working.sync_parents(directory, paths)
            require(
                _worktree_result(registry.get(run.id), checkout) == result,
                "The authorized result changed before confirming apply",
            )
            combined = working.combined(root, intent)
            require(working.source(root) == src, "Owner HEAD, branch or index changed during apply")
        except (Invalid, OSError) as exc:
            if intent.started:
                return _reply(run, result, intent, paths, str(exc))
            grant.release()
            registry.checkpoint_owner_apply(run.id, intent, None)
            raise
        confirmed = intent.model_copy(
            update={"confirmed": True, "combined_sha256": combined.sha256}
        )
        registry.checkpoint_owner_apply(run.id, intent, confirmed)
        grant.release()
        return _reply(run, result, confirmed, paths)


def verify_combined_result(root: Path, run_id: str, check_id: str) -> CombinedCheckResult:
    locations = owner_apply_locations(root)
    run = Registry(root).get(run_id)
    intent = run.owner_apply
    require(
        run.mode == "worktree"
        and intent is not None
        and intent.confirmed
        and intent.combined_sha256 is not None,
        "Combined verification needs a confirmed apply with a recorded checkout snapshot",
    )
    assert intent is not None and intent.combined_sha256 is not None
    checkout = _identity(root)
    _original_checkout(run, checkout)
    result = _worktree_result(run, checkout)
    require(intent.result_id == result.result_id, "The authorized result receipt changed")
    profile = load_installed_profile(locations.installation, root)["data"]
    require_trust(locations)
    require(
        load_installed_profile(locations.installation, root)["data"] == profile,
        "Registered check policy changed during authorization",
    )
    spec = registered_check(profile, check_id, list(intent.after))
    declared = next(
        (item for item in project_checks(profile, all_processes=False) if item["id"] == check_id),
        None,
    )
    require(declared is not None, "Combined verification requires a registered Implement check")
    assert declared is not None
    require(
        not (declared.get("decision") or declared.get("approval_action") or declared.get("after"))
        and spec["kind"] not in ("observation", "codegen"),
        "Combined verification requires an independently runnable read-only registered check",
    )
    assert spec["kind"] != "observation"
    execution = spec["execution"]
    require(
        not any(
            execution.get(field)
            for field in ("stages", "outputs", "runner", "result_format", "sandbox")
        )
        and execution.get("mode") != "update"
        and not verification.is_filtered_make(execution),
        "This check requires its normal runner, outputs or composite stages",
    )
    snapshot = working.combined(root, intent)
    require(snapshot.sha256 == intent.combined_sha256, "Combined checkout changed since apply")
    directory = storage_directory(root, f"{MEMORY}/{run.id}/combined-checks", control=True)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_dir = Path(tempfile.mkdtemp(prefix="check-", dir=directory))
    stdout, stderr, receipt = (
        log_dir / name for name in ("stdout.log", "stderr.log", "receipt.json")
    )
    selection = None
    with tempfile.TemporaryDirectory(prefix="factory-combined-") as temporary:
        copy = Path(temporary).resolve()
        before = working.materialize(root, snapshot, copy)
        require(
            working.combined(root, intent).sha256 == snapshot.sha256,
            "Combined checkout changed during capture",
        )
        require_trust(locations)
        require(
            _worktree_result(Registry(root).get(run.id), checkout) == result,
            "The authorized result changed before combined verification",
        )
        for name in execution.get("inputs", ()):
            require(
                name in before, f"Registered check input is absent from the combined copy: {name}"
            )
        cwd = copy if execution["cwd"] == "." else safe_path(copy, execution["cwd"], exists=False)
        require(cwd.is_dir(), "Registered check directory is absent from the combined copy")
        started = time.time()
        process = run_project_process(execution, cwd, stdout, stderr=stderr, project_root=root)
        reason = process["error"]
        code = process["exit_code"]
        if (
            reason is None
            and code is not None
            and code >= 0
            and verification.requires_selection(spec, passed=code == 0)
        ):
            observations = verification.capture(stdout, copy, started, code, stderr=stderr)
            selection, reason = verification.selected_tests(
                stdout, spec, before, observations, stderr=stderr
            )
            reason = reason or verification.observation_error(
                execution, observations, passed=code == 0
            )
    try:
        require(
            working.combined(root, intent).sha256 == snapshot.sha256,
            "Combined checkout changed during the check",
        )
    except (Invalid, OSError) as exc:
        reason = str(exc)
    if code is None or code < 0:
        reason = reason or "Registered check did not exit normally"
    report = CombinedCheckResult(
        run_id=run.id,
        accepted_sha=result.accepted,
        combined_sha256=snapshot.sha256,
        check_id=check_id,
        command_sha256=graph_identity(spec),
        outcome="BLOCKED" if reason else "PASS" if code == 0 else "FAIL",
        exit_code=code,
        selected=selection["selected"] if selection else None,
        completed=selection["completed"] if selection else None,
        skipped=selection.get("skipped", 0) if selection else None,
        diagnostic=reason,
        stdout=str(stdout),
        stderr=str(stderr),
        receipt=str(receipt),
    )
    atomic_json(receipt, report.model_dump(mode="json", exclude_none=True))
    return report


def publish_result(
    root: Path, run_id: str, delivery: Delivery, *, automatic: bool = False
) -> dict[str, str] | None:
    registry = Registry(root)
    run = registry.get(run_id)
    require(run.private_input is None, "A private Worktree cannot be published")
    with lock(storage_file(root, f"{MEMORY}/{run.id}/delivery.lock", control=True), wait=True):
        run = registry.get(run.id)
        require(run.private_input is None, "A private Worktree cannot be published")
        if automatic and (run.requested_delivery_done or run.delivery_error is not None):
            return None
        requested = run.request.delivery
        require(
            not automatic or delivery == requested, "Automatic delivery differs from the request"
        )
        checkout = physical_checkout(root)
        locations = bound_project_locations(root)
        require(
            locations is None or checkout == locations.workspace == locations.project.checkout,
            "Delivery requires the originally attached checkout",
        )

        receipt, git = _accepted_receipt(root, run)
        destination = None
        target = delivery
        if isinstance(delivery, PullRequestDelivery):
            base = delivery.base or registry.inferred_pr_base(run)
            require(base, "Specify --base for a run without an unambiguous source branch")
            assert base is not None
            _branch_ref(root, base)
            require(
                run.pr_recipient is not None or not automatic,
                "Confirm the original GitHub remote with an explicit runs pr request",
            )
            destination = remote_destination(root, delivery.remote)
            require(
                run.pr_recipient is None or run.pr_recipient == destination.recipient,
                "Restore the original GitHub remote before publishing this run",
            )
            target = PullRequestDelivery(remote=delivery.remote, base=base)
            key = f"pr:{delivery.remote}:{base}"
        else:
            _branch_ref(root, delivery.branch)
            key = f"branch:{delivery.branch}"

        authorization = DeliveryIntent(
            result_id=receipt.result_id,
            target=target,
            recipient=destination.recipient if destination is not None else None,
            checkout_sha256=graph_identity(checkout.model_dump(mode="json")),
        )
        existing = run.delivery_intents.get(key)
        if existing is not None:
            require(
                existing
                == authorization.model_copy(
                    update={
                        "push_started": existing.push_started,
                        "effect_started": existing.effect_started,
                    }
                ),
                "The authorized delivery result or target changed",
            )
        if destination is not None:
            require(
                not any(
                    other != key
                    and other not in run.deliveries
                    and isinstance(pending.target, PullRequestDelivery)
                    and (pending.push_started or pending.effect_started)
                    for other, pending in run.delivery_intents.items()
                ),
                "Reconcile the original GitHub pull request before authorizing another target",
            )
        intent = existing or authorization

        def checkpoint(
            current: Run, expected: DeliveryIntent | None, update: DeliveryIntent
        ) -> Run:
            require(
                current.result_id == update.result_id
                and current.delivery_intents.get(key) == expected
                and current.pr_recipient == run.pr_recipient,
                "Delivery intent or recipient changed",
            )
            return current.model_copy(
                update={
                    "delivery_intents": {**current.delivery_intents, key: update},
                    "pr_recipient": destination.recipient
                    if destination is not None
                    else run.pr_recipient,
                }
            )

        if existing is None:
            run = registry.change(run.id, lambda current: checkpoint(current, None, intent))

        def verify() -> None:
            current = registry.get(run.id)
            require(
                physical_checkout(root) == checkout
                and current.delivery_intents.get(key) == intent
                and current.result_id == intent.result_id
                and current.pr_recipient == run.pr_recipient,
                "Authorized delivery checkout, result or intent changed",
            )
            if destination is not None:
                require(
                    remote_destination(root, destination.recipient.remote) == destination,
                    "Authorized GitHub destination changed before delivery",
                )
            require(
                _accepted_receipt(root, current) == (receipt, git),
                "Accepted delivery evidence changed",
            )

        def begin_effect(field: Literal["push_started", "effect_started"]) -> None:
            nonlocal intent
            verify()
            started = intent.model_copy(update={field: True})
            registry.change(run.id, lambda current: checkpoint(current, intent, started))
            intent = started

        reconcile_only = intent.effect_started or key in run.deliveries
        if isinstance(target, BranchDelivery):
            value = deliver_branch(
                root,
                git.head,
                target.branch,
                reconcile_only=reconcile_only,
                before_create=lambda: begin_effect("effect_started"),
            )
            matches_request = target == requested
        else:
            assert target.base is not None and destination is not None
            value = deliver_pr(
                root,
                run.id,
                git.head,
                target.base,
                destination,
                reconcile_only=reconcile_only,
                reconcile_push=intent.push_started,
                before_push=lambda: begin_effect("push_started"),
                before_create=lambda: begin_effect("effect_started"),
            )
            matches_request = (
                isinstance(requested, PullRequestDelivery)
                and requested.remote == target.remote
                and requested.base in (None, target.base)
            )
        verify()

        def confirm(current: Run) -> Run:
            require(
                current.result_id == intent.result_id
                and current.delivery_intents.get(key) == intent
                and current.pr_recipient == run.pr_recipient
                and current.deliveries.get(key, value) == value,
                "Delivery acknowledgement differs from the recorded intent or outcome",
            )
            return current.model_copy(
                update={
                    "deliveries": {**current.deliveries, key: value},
                    "delivery_error": None if matches_request else current.delivery_error,
                    "requested_delivery_done": current.requested_delivery_done or matches_request,
                }
            )

        registry.change(run.id, confirm)
        return {"run_id": run.id, "accepted_sha": git.head, "delivery": value}
