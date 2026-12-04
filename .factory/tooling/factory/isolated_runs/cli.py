"""Submit and address isolated Implement runs."""

import argparse
from pathlib import Path

from factory.cli_output import emit_json
from factory.database.sqlite.isolated_run_registry import Registry
from factory.isolated_runs.contracts import (
    Answer,
    BranchDelivery,
    Delivery,
    PullRequestDelivery,
    Request,
)
from factory.isolated_runs.host import answer, serve, wake
from factory.isolated_runs.project import control_root, submit
from factory.isolated_runs.publication import publish_result
from factory.isolated_runs.receiver import ask
from factory.runtime.workflow_core import require


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--workspace", default=".", help="Path to the controlling checkout")
    parser.add_argument(
        "--config", default=".factory/factory.yaml", help="Controlling factory YAML"
    )
    actions = parser.add_subparsers(dest="action", required=True, metavar="COMMAND")
    put = actions.add_parser("submit", help="Register an isolated Implement request")
    put.add_argument("--key", required=True, help="Retry with this key, inputs and config path")
    put.add_argument("--task", required=True, help="Complete bounded owner request")
    put.add_argument("--mode", choices=("container", "worktree"), help="Override configured mode")
    put.add_argument("--after", help="Run ID whose accepted result is the base")
    destination = put.add_mutually_exclusive_group()
    destination.add_argument("--branch", help="Create this local branch after acceptance")
    destination.add_argument("--pr", action="store_true", help="Publish a PR after acceptance")
    put.add_argument("--base", help="PR target branch, required if source branches are ambiguous")
    put.add_argument("--remote", help="GitHub remote for a requested PR")
    actions.add_parser("list", help="List registered runs in submission order")
    for name, help_text in (
        ("status", "Inspect a run"),
        ("stop", "Request a run stop"),
        ("answer", "Answer an open owner question"),
        ("branch", "Restore an accepted run to a branch"),
        ("pr", "Publish an accepted run as a PR"),
        ("after", "Change an unadmitted dependency"),
    ):
        command = actions.add_parser(name, help=help_text)
        command.add_argument("run_id", help="ID returned by submit")
        if name == "stop":
            command.add_argument("reason", help="Owner's reason for stopping")
        elif name == "answer":
            command.add_argument("question", help="Question ID shown in status")
            command.add_argument("text", help="Owner's answer")
            command.add_argument(
                "--authorize-failure",
                action="store_true",
                help="Authorize the requested final failure",
            )
        elif name == "branch":
            command.add_argument("name", help="Local result branch name")
        elif name == "pr":
            command.add_argument(
                "--base", help="PR target branch, required if source branches are ambiguous"
            )
            command.add_argument("--remote", default="origin", help="GitHub remote name")
        elif name == "after":
            command.add_argument("predecessor", help="Replacement run ID")
    question = actions.add_parser("ask", help="Pause the managed Implement for an owner answer")
    question.add_argument("text", help="Question to show the owner")
    question.add_argument(
        "--final-failure", action="store_true", help="Ask permission to close as failed"
    )
    actions.add_parser("recover", help="Resume monitoring registered runs")
    actions.add_parser("serve", help="Drive the host graph until its queue is empty")
    return parser


def _destination(args: argparse.Namespace) -> Delivery | None:
    require(args.pr or not (args.base or args.remote), "--base and --remote require --pr")
    if args.pr:
        return PullRequestDelivery(base=args.base, remote=args.remote or "origin")
    if args.branch is not None:
        return BranchDelivery(branch=args.branch)
    return None


def _operation(root: Path, args: argparse.Namespace) -> object:
    registry = Registry(root)
    match args.action:
        case "submit":
            request = Request(
                key=args.key,
                task=args.task,
                mode=args.mode,
                predecessor=args.after,
                delivery=_destination(args),
            )
            run = submit(root, args.config, request)
            wake(root)
            return run.public()
        case "list":
            return [run.public() for run in registry.list()]
        case "status":
            return registry.get(args.run_id).public(detail=True)
        case "stop":
            require(args.reason.strip(), "Stop reason must not be blank")
            run = registry.stop(args.run_id, args.reason)
            wake(root)
            return run.public()
        case "answer":
            require(args.text.strip(), "Owner answer must not be blank")
            run = answer(
                registry,
                args.run_id,
                Answer(
                    question=args.question, text=args.text, authorize_failure=args.authorize_failure
                ),
            )
            wake(root)
            return run.public()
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
            wake(root)
            return [run.public() for run in registry.list(open_only=True)]
        case "serve":
            serve(root)
            return {"state": "idle"}
    raise AssertionError("Unregistered isolated run command")


def execute(args: argparse.Namespace) -> None:
    if args.action == "ask":
        result: object = ask(
            Path(args.workspace).resolve(), args.text, final_failure=args.final_failure
        ).model_dump(mode="json")
    else:
        result = _operation(control_root(args.workspace), args)
    emit_json({"ok": True, "result": result})
