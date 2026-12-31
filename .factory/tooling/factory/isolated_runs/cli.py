"""Submit and address isolated Implement runs."""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from factory.cli_output import emit_json, json_mode
from factory.contracts.runs import (
    AnswerResult,
    AppliedResult,
    ApplyCommand,
    CallContext,
    CheckoutSubmitContext,
    CombinedCheckResult,
    OwnerAnswerResult,
    ProposalResult,
    RunAddress,
    RunControl,
    RunSnapshot,
)
from factory.control.service import Control, verified_result
from factory.database.sqlite.adapter import use_project_store
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.arguments import build_parser as build_parser
from factory.isolated_runs.arguments import positive_integer as positive_integer
from factory.isolated_runs.binding import (
    Binding,
    control_directory,
    read_binding,
)
from factory.isolated_runs.contracts import (
    BranchDelivery,
    Delivery,
    PullRequestDelivery,
    Request,
)
from factory.isolated_runs.diagnostics import host_report, live_status, recover_run
from factory.isolated_runs.host import answer, installed_registration, owner_answer, serve, wake
from factory.isolated_runs.hosts import configured_targets, select_host
from factory.isolated_runs.project import (
    DirtyCheckout,
    control_root,
    prepare_bound_storage,
    preview,
    propose,
    require_submit_operator,
    submit,
)
from factory.isolated_runs.publication import (
    apply_worktree_result,
    publish_result,
    result_preview,
    verify_combined_result,
)
from factory.isolated_runs.receiver_commands import ask
from factory.isolated_runs.result_export import verify_export
from factory.isolated_runs.service import require_owner
from factory.locations import Installation, resolve_project
from factory.project.initialize import require_trust
from factory.project.profile_io import (
    bound_project_locations,
    configured_policy,
    use_project_locations,
)
from factory.runtime.contracts import runtime_fingerprint
from factory.runtime.graph_inputs import PROPOSAL, ProposedGraph, approved_plan_graph
from factory.runtime.implement_runtime import (
    acknowledge_pilot_answer,
    acknowledge_worker_answer,
    ask_worker_question,
    issue_pilot_answer,
    open_pilot_question,
)
from factory.runtime.observability.cli import _checkout_usage, display_usage
from factory.runtime.workflow import Ledger
from factory.runtime.workflow_config import METHOD_CONFIG
from factory.runtime.workflow_core import lock, require

PROJECT_EVIDENCE = frozenset({"artifacts", "report", "export-artifact", "export", "logs", "verify"})


def _destination(args: argparse.Namespace) -> Delivery | None:
    require(args.pr or not (args.base or args.remote), "--base and --remote require --pr")
    if args.pr:
        return PullRequestDelivery(base=args.base, remote=args.remote or "origin")
    if args.branch is not None:
        return BranchDelivery(branch=args.branch)
    return None


def _worker_ledger(binding: Binding) -> Ledger:
    fingerprint = binding.runtime_sha256
    require(fingerprint is not None, "Answer exchange requires a bound Runtime")
    assert fingerprint is not None
    if binding.intake is None:
        require(binding.task == "factory-pilot:sha256:" + fingerprint, "Pilot binding is invalid")
    else:
        scope = binding.worker_scope
        require(
            scope is not None
            and scope.address.run_id == binding.run_id
            and scope.resource_id == binding.resource_id
            and scope.start_attempt_id == binding.start_attempt_id,
            "Worker scope does not match its bound Runtime",
        )
    ledger = Ledger(Path(binding.workspace))
    state = ledger.read()
    require(
        state["run_id"] == binding.run_id and runtime_fingerprint(state) == fingerprint,
        "Worker journal does not match its binding",
    )
    return ledger


def _owner_root(workspace: str) -> Path:
    root = control_root(workspace)
    require_owner(root)
    return root


def _control(root: Path, registry: Registry, *, read_profile: str | None = None) -> RunControl:
    installed = bound_project_locations(root) is not None

    def wake_pending() -> None:
        if not installed or registry.list(open_only=True):
            wake(root)

    return Control(
        registry,
        submit_request=lambda config, request: submit(
            root,
            config,
            request,
            registration=(lambda: installed_registration(root)) if installed else None,
        ),
        answer_owner=lambda run_id, reply: answer(registry, run_id, reply),
        find_owner_answer=owner_answer,
        wake=wake_pending,
        wake_after_submit=not installed,
        checkout=root,
        read_profile=read_profile,
        result_preview=lambda run_id: result_preview(root, run_id),
        apply_result=lambda run_id, command: apply_worktree_result(root, run_id, command),
        verify_result=lambda run_id, check_id: verify_combined_result(root, run_id, check_id),
    )


def _context(factory_id: str | None, action: str) -> CallContext:
    require(factory_id is not None, "Factory identity is unavailable")
    assert factory_id is not None
    return CallContext(factory_id=factory_id, actions=frozenset({action}))


def _answer_result(reply: AnswerResult) -> dict[str, object]:
    if isinstance(reply, OwnerAnswerResult):
        summary = reply.summary.model_dump(mode="json", exclude_unset=True)
        if reply.receipt is not None:
            summary["answer_receipt"] = reply.receipt.model_dump(mode="json")
        return summary
    return reply.model_dump(mode="json", exclude={"kind"}, exclude_unset=True)


def _proposal_input(root: Path, args: argparse.Namespace) -> ProposedGraph:
    require(
        bool(args.plan) == bool(args.source_id)
        and (args.plan or not (args.scope or args.ac or args.decomposition)),
        "Use --plan with --source-id; --scope, --ac and --decomposition require --plan",
    )
    graph = PROPOSAL.validate_json(args.file.read_bytes())
    if args.plan is None:
        return graph
    require(args.source_id not in graph["sources"], "Approved plan source ID is already present")
    return approved_plan_graph(
        root,
        graph,
        args.source_id,
        args.plan,
        scope=args.scope or "all",
        selected_acceptance_ids=args.ac,
        decomposition_run=args.decomposition,
    )


def _submit_operation(root: Path, args: argparse.Namespace, registry: Registry) -> object:
    request = Request(
        key=args.key,
        task=args.task,
        mode=args.mode,
        predecessor=args.after,
        delivery=_destination(args),
        host=args.host,
        snapshot=args.snapshot,
        include=tuple(sorted(args.include)),
        accept_local_commit=args.accept_local_commit,
    )
    locations = bound_project_locations(root)
    if locations is not None and registry.existing(request, METHOD_CONFIG) is None:
        require_trust(locations)
    return (
        _control(root, registry)
        .submit(CheckoutSubmitContext(root), None, args.config, request)
        .summary.model_dump(mode="json", exclude_unset=True)
    )


def _recover_operation(root: Path, args: argparse.Namespace, registry: Registry) -> object:
    require(
        bool(args.verify_unstarted) == bool(args.dispatch),
        "--verify-unstarted and --dispatch must be supplied together",
    )
    require(args.run_id is not None or args.verify_unstarted is None, "Run ID is required")
    if args.run_id is not None:
        run_before = registry.get(args.run_id)
        if bound_project_locations(root) is not None:
            require(
                not args.verify_unstarted
                and (
                    (run_before.operation == "preparation" and bool(run_before.worktree_setup))
                    or (
                        run_before.mode in {"shared", "worktree"}
                        and run_before.intake is not None
                        and run_before.operation
                        in {"startup", "observation", "owner", "reconciliation"}
                    )
                ),
                "Installed recovery needs a prepared Local Runtime or Worktree setup",
            )
        run = recover_run(
            root,
            registry,
            run_before,
            verify_unstarted=args.verify_unstarted,
            dispatch_id=args.dispatch,
        )
        wake(root)
        return run.public(detail=True)
    require(
        bound_project_locations(root) is None,
        "Installed Worktree setup recovery requires a run ID",
    )
    wake(root)
    active = registry.list(open_only=True)
    targets = {target.connection: target for target in configured_targets(root)}
    targets.update({run.target.connection: run.target for run in active if run.target is not None})
    rows = [run.public() for run in active]
    if not targets:
        return rows
    return {
        "runs": rows,
        "host_checks": [host_report(root, target) for target in targets.values()],
    }


def _result_operation(root: Path, args: argparse.Namespace, registry: Registry) -> object:
    context = _context(registry.project_id(), "check-result" if args.check else "read")
    address = RunAddress(factory_id=context.factory_id, run_id=args.run_id)
    control = _control(root, registry)
    if args.check:
        return control.check_result(context, address, args.check)
    return control.result(context, address).model_dump(mode="json", exclude_none=True)


def _operation(root: Path, args: argparse.Namespace, *, read_profile: str | None = None) -> object:
    if args.action == "propose":
        require_submit_operator(root)
        graph = _proposal_input(root, args)
        result = ProposalResult(id=propose(root, args.config, graph))
        return result.model_dump(mode="json")
    registry = Registry(root)
    if args.action in PROJECT_EVIDENCE:
        return _project_evidence(
            _control(root, registry, read_profile=read_profile), registry, args
        )
    match args.action:
        case "submit":
            return _submit_operation(root, args, registry)
        case "list":
            factory_id = registry.project_id()
            if factory_id is None:
                return []
            summaries = _control(root, registry).list(
                _context(factory_id, "read"), factory_id, args.limit
            )
            return [summary.model_dump(mode="json", exclude_unset=True) for summary in summaries]
        case "status":
            context = _context(registry.project_id(), "read")
            address = RunAddress(factory_id=context.factory_id, run_id=args.run_id)
            summary = _control(root, registry).get(context, address)
            if args.live:
                status = live_status(root, registry.get(args.run_id))
                view = RunSnapshot.model_validate(status)
                return {
                    **view.model_dump(mode="json", exclude_unset=True),
                    "address": address.model_dump(mode="json"),
                    "project_id": status.get("profile_id"),
                    "intake": "accepted" if view.result_id else "pending",
                    "live": status["live"],
                }
            return summary.model_dump(mode="json", exclude_unset=True)
        case "stop":
            context = _context(registry.project_id(), "stop")
            address = RunAddress(factory_id=context.factory_id, run_id=args.run_id)
            stopped = _control(root, registry).stop(context, address, args.reason)
            return stopped.model_dump(mode="json", exclude_unset=True)
        case "answer":
            context = _context(registry.project_id(), "answer")
            address = RunAddress(factory_id=context.factory_id, run_id=args.run_id)
            reply = _control(root, registry).answer(
                context, address, args.question, args.text, args.authorize_failure
            )
            return _answer_result(reply)
        case "result":
            return _result_operation(root, args, registry)
        case "apply":
            context = _context(registry.project_id(), "apply")
            address = RunAddress(factory_id=context.factory_id, run_id=args.run_id)
            return _control(root, registry).apply(
                context, address, ApplyCommand(key=args.key, preview_sha256=args.preview)
            )
        case "branch":
            return publish_result(root, args.run_id, BranchDelivery(branch=args.name))
        case "pr":
            return publish_result(
                root, args.run_id, PullRequestDelivery(base=args.base, remote=args.remote)
            )
        case "after":
            run = registry.retarget(args.run_id, args.predecessor)
            wake(root)
            return run.public()
        case "recover":
            return _recover_operation(root, args, registry)
        case "drain" | "undrain":
            target = select_host(root, args.host)
            report = host_report(root, target, draining=args.action == "drain")
            if args.action == "undrain":
                wake(root)
            return report
        case "serve":
            if args.service:
                serve(root, persistent=True)
            else:
                serve(root)
            return {"state": "idle"}
    raise AssertionError("Unregistered isolated run command")


def execute_installed(installation: Installation, args: argparse.Namespace) -> int:
    if args.action == "verify" and args.archive is not None:
        return _verify_detached(args.archive, args.run_id)
    require(
        args.action
        in {
            "preview",
            "propose",
            "submit",
            "list",
            "status",
            "watch",
            "answer",
            "stop",
            "usage",
            "serve",
            "recover",
            "result",
            "apply",
            "branch",
            *PROJECT_EVIDENCE,
        }
        and not (args.action == "status" and args.live),
        "Installed operation requires the bound Control host",
    )
    root = _owner_root(args.workspace)
    if args.action in {
        "preview",
        "propose",
        "submit",
        "answer",
        "stop",
        "serve",
        "recover",
        "result",
        "apply",
        "branch",
    }:
        require_submit_operator(root)
    locations = resolve_project(installation, root)
    if locations is None and args.action == "list":
        emit_json({"ok": True, "result": []})
        return 0
    require(locations is not None, "Run factory project init to attach and approve this checkout.")
    assert locations is not None
    with use_project_store(locations), use_project_locations(locations):
        if args.config is None:
            args.config = METHOD_CONFIG
        read_profile = (
            configured_policy(installation.method / "factory.yaml", root)["data"]["id"]
            if args.action in PROJECT_EVIDENCE
            else None
        )
        if args.action in {"propose", "preview", "branch"}:
            require_trust(locations)
        if args.action == "branch":
            require(
                control_directory() is None and Registry(root).get(args.run_id).mode == "worktree",
                "Installed branch publication requires a Local owner and a Worktree result",
            )
        if os.name == "posix" and args.action == "propose":
            prepare_bound_storage(root, provision=True)
        return _execute_operation(root, args, read_profile=read_profile)


def _execute_operation(
    root: Path, args: argparse.Namespace, *, read_profile: str | None = None
) -> int:
    if args.action == "watch":
        registry = Registry(root)
        context = _context(registry.project_id(), "read")
        address = RunAddress(factory_id=context.factory_id, run_id=args.run_id)
        cursor = args.after
        for event in _control(root, registry).watch(context, address, cursor):
            print(
                json.dumps(event.model_dump(mode="json", exclude_unset=True), ensure_ascii=False),
                file=sys.stderr if json_mode.get() else sys.stdout,
                flush=True,
            )
            cursor = event.cursor
        emit_json({"ok": True, "result": {"cursor": cursor}})
        return 0
    if args.action == "usage":
        usage = _checkout_usage(root, args.run_id, args.config)
        if json_mode.get():
            emit_json({"ok": True, "result": usage.model_dump(mode="json")})
        else:
            print(display_usage(usage))
        return 0
    try:
        result = (
            preview(root, args.config, args.task, tuple(sorted(args.include)))
            if args.action == "preview"
            else _operation(root, args, read_profile=read_profile)
        )
    except DirtyCheckout as exc:
        emit_json(
            {
                "ok": False,
                "error": {"code": "DIRTY_CHECKOUT", "message": str(exc)},
                "suggestion": exc.suggestion,
            }
        )
        return 1
    if isinstance(result, AppliedResult):
        ok = result.state == "applied"
        emit_json({"ok": ok, "result": result.model_dump(mode="json", exclude_none=True)})
        return 0 if ok else 1
    if isinstance(result, CombinedCheckResult):
        ok = result.outcome == "PASS"
        emit_json({"ok": ok, "result": result.model_dump(mode="json", exclude_none=True)})
        return 0 if ok else 1
    emit_json({"ok": True, "result": result})
    return 0


def _verify_detached(directory: Path, run_id: str) -> int:
    manifest = verify_export(directory, run_id)
    emit_json(
        {
            "ok": True,
            "result": {
                **verified_result(manifest.receipt, "not_checked"),
                "members": [member.model_dump(mode="json") for member in manifest.members],
            },
        }
    )
    return 0


def _project_evidence(control: RunControl, registry: Registry, args: argparse.Namespace) -> object:
    context = _context(registry.project_id(), "read")
    address = RunAddress(factory_id=context.factory_id, run_id=args.run_id)
    match args.action:
        case "artifacts":
            return control.artifacts(context, address)
        case "report":
            return control.report(context, address, args.node, args.dispatch)
        case "export-artifact":
            return control.export_artifact(context, address, args.path, args.output)
        case "logs":
            return control.logs(context, address)
        case "verify":
            return control.verify(context, address)
        case "export":
            return control.export(context, address, args.output)
    raise AssertionError("Unregistered project evidence command")


def execute(args: argparse.Namespace) -> int | None:
    if args.action in {"ask", "ack-answer"} and (
        channel := os.environ.get("FACTORY_PILOT_REPORT_SOCKET")
    ):
        require(
            args.node
            and args.dispatch
            and (args.node, args.dispatch)
            == (os.environ.get("FACTORY_PILOT_NODE"), os.environ.get("FACTORY_PILOT_DISPATCH")),
            "Worker question differs from the assigned node or dispatch",
        )
        if args.action == "ask":
            reply = ask_worker_question(
                Path(channel), args.node, args.dispatch, args.text, final_failure=args.final_failure
            )
        else:
            reply = acknowledge_worker_answer(
                Path(channel),
                args.node,
                args.dispatch,
                args.question,
                args.command,
                args.proof_file,
            )
        emit_json({"ok": True, "result": reply})
        return None
    if args.action == "verify" and args.archive is not None:
        return _verify_detached(args.archive, args.run_id)
    if args.action == "ack-answer":
        directory = control_directory()
        require(directory is not None, "Answer acknowledgement requires a bound Runtime")
        assert directory is not None
        binding = read_binding(directory)
        require(
            (os.environ.get("FACTORY_PILOT_NODE"), os.environ.get("FACTORY_PILOT_DISPATCH"))
            == (args.node, args.dispatch),
            "Worker attempt binding does not match",
        )
        with lock(directory / "receiver.lock", wait=True):
            require(not (directory / "stop.json").exists(), "Run was stopped")
            question = acknowledge_pilot_answer(
                _worker_ledger(binding),
                args.node,
                args.question,
                args.command,
                args.dispatch,
                args.proof_file,
            )
        emit_json(
            {"ok": True, "result": {"question": question["id"], "delivery": question["delivery"]}}
        )
        return None
    if args.action == "ask":
        directory = control_directory()
        ask_binding = read_binding(directory) if directory is not None else None
        worker = (os.environ.get("FACTORY_PILOT_NODE"), os.environ.get("FACTORY_PILOT_DISPATCH"))
        if ask_binding is not None and (
            any((*worker, args.node, args.dispatch))
            or (
                (ask_binding.pilot_bundle_sha256 is not None or ask_binding.intake is not None)
                and not args.final_failure
            )
        ):
            require(bool(args.node and args.dispatch), "Worker questions require node and dispatch")
            require(
                worker == (args.node, args.dispatch),
                "Worker attempt binding does not match",
            )
            assert directory is not None
            ledger = _worker_ledger(ask_binding)
            with lock(directory / "receiver.lock", wait=True):
                require(not (directory / "stop.json").exists(), "Run was stopped")
                question = open_pilot_question(
                    ledger,
                    args.node,
                    args.dispatch,
                    args.text,
                    final_failure=args.final_failure,
                )
            while True:
                with lock(directory / "receiver.lock", wait=True):
                    require(not (directory / "stop.json").exists(), "Run was stopped")
                    delivery = issue_pilot_answer(ledger, question["id"])
                if delivery is not None:
                    delivered, proof_path = delivery
                    result: object = {
                        "question": delivered["id"],
                        "command": delivered["command_id"],
                        "dispatch": delivered["dispatch_id"],
                        "epoch": delivered["epoch"],
                        "answer": delivered["answer"],
                        "authorize_failure": delivered["authorize_failure"],
                        "proof_file": proof_path,
                    }
                    emit_json({"ok": True, "result": result})
                    sys.stdout.flush()
                    return None
                time.sleep(0.25)
        else:
            require(not (args.node or args.dispatch), "Node and dispatch require a bound worker")
            result = ask(
                Path(args.workspace).resolve(), args.text, final_failure=args.final_failure
            ).model_dump(mode="json")
    else:
        return _execute_operation(_owner_root(args.workspace), args)
    emit_json({"ok": True, "result": result})
    return None
