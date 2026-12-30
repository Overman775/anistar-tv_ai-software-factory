"""Describe runs without loading the run engine."""

import argparse
from pathlib import Path


def positive_integer(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def build_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--workspace", default=".", help="Path to the controlling checkout")
    parser.add_argument(
        "--config",
        default=".factory/factory.yaml",
        help="Selected method settings (source default: .factory/factory.yaml)",
    )
    actions = parser.add_subparsers(dest="action", required=True, metavar="COMMAND")
    proposal = actions.add_parser("propose", help="Qualify a JSON Implement proposal")
    proposal.add_argument("--file", required=True, type=Path, help="ProposedGraph JSON file")
    proposal.add_argument("--plan", help="Path to an approved plan relative to the checkout")
    proposal.add_argument("--source-id", help="Graph source ID for --plan")
    proposal.add_argument("--scope", action="append", help="Approved scope item, repeatable")
    proposal.add_argument("--ac", action="append", help="Selected acceptance ID, repeatable")
    proposal.add_argument("--decomposition", help="Published decomposition run for --plan")
    view = actions.add_parser("preview", help="Preview exact private Worktree inputs")
    view.add_argument("--task", required=True, help="ID of the qualified Implement proposal")
    view.add_argument("--mode", required=True, choices=("worktree",))
    view.add_argument("--include", action="append", default=[], metavar="PATH")
    put = actions.add_parser("submit", help="Register an isolated Implement request")
    put.add_argument("--key", required=True, help="Retry with this key, inputs and config path")
    put.add_argument("--task", required=True, help="ID of the qualified Implement proposal")
    put.add_argument("--mode", choices=("container", "worktree"), help="Override configured mode")
    put.add_argument("--snapshot", help="Approved Worktree preview digest")
    put.add_argument("--include", action="append", default=[], metavar="PATH")
    put.add_argument("--accept-local-commit", action="store_true", help="Authorize a local commit")
    put.add_argument("--host", help="Sandbox host name from .factory/hosts.local.yaml")
    put.add_argument("--after", help="Run ID whose accepted result is the base")
    destination = put.add_mutually_exclusive_group()
    destination.add_argument("--branch", help="Create this local branch after acceptance")
    destination.add_argument("--pr", action="store_true", help="Publish a PR after acceptance")
    put.add_argument("--base", help="PR target branch, required if source branches are ambiguous")
    put.add_argument("--remote", help="GitHub remote for a requested PR")
    listing = actions.add_parser("list", help="List registered runs in submission order")
    listing.add_argument(
        "--limit",
        type=positive_integer,
        metavar="N",
        help="Show the first N runs (positive integer)",
    )
    verification = actions.add_parser(
        "verify", help="Verify the accepted result or an explicit portable copy"
    )
    verification.add_argument("run_id", help="ID returned by submit")
    verification.add_argument(
        "--archive", type=Path, metavar="DIR", help="Verify a portable result without a project"
    )
    for name, help_text in (
        ("status", "Inspect a run"),
        ("usage", "Read local measured usage for a run"),
        ("watch", "Follow saved run events"),
        ("logs", "Read the sanitized command diagnostic for a run"),
        ("artifacts", "List accepted logical artifacts for a run"),
        ("report", "Read the exact original report and assignment"),
        ("export-artifact", "Copy a verified artifact to a new file"),
        ("export", "Publish a verified portable result to a new directory"),
        ("stop", "Request a run stop"),
        ("answer", "Answer an open owner question"),
        ("result", "Inspect an accepted Worktree contribution and owner choices"),
        ("apply", "Apply the reviewed Worktree contribution without staging it"),
        ("branch", "Restore an accepted run to a branch"),
        ("pr", "Publish an accepted run as a PR"),
        ("after", "Change an unadmitted dependency"),
    ):
        command = actions.add_parser(name, help=help_text)
        command.add_argument("run_id", help="ID returned by submit")
        if name == "report":
            command.add_argument("node", help="Node ID from the run")
            command.add_argument("dispatch", help="Exact original dispatch ID for this node")
        if name == "export-artifact":
            command.add_argument("path", help="Exact logical path from runs artifacts")
            command.add_argument("output", type=Path, help="New file to receive the original bytes")
        if name == "export":
            command.add_argument(
                "--output",
                type=Path,
                required=True,
                metavar="DIR",
                help="New portable result directory",
            )
        if name == "status":
            command.add_argument(
                "--live",
                action="store_true",
                help="Read the known environment once on the source Control host",
            )
        elif name == "watch":
            command.add_argument("--after", help="Resume strictly after this run cursor")
        elif name == "stop":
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
        elif name == "apply":
            command.add_argument("--key", required=True, help="Owner request key; reuse on retry")
            command.add_argument("--preview", required=True, help="Current result preview digest")
        elif name == "result":
            command.add_argument(
                "--check", metavar="ID", help="Run this registered check on the combined result"
            )
        elif name == "pr":
            command.add_argument(
                "--base", help="PR target branch, required if source branches are ambiguous"
            )
            command.add_argument("--remote", default="origin", help="GitHub remote name")
        elif name == "after":
            command.add_argument("predecessor", help="Replacement run ID")
    question = actions.add_parser(
        "ask", help="Ask the owner about an assigned task or run decision"
    )
    question.add_argument("text", help="Question to show the owner")
    question.add_argument("--node", help="Managed assignment node")
    question.add_argument("--dispatch", help="Exact managed assignment dispatch")
    question.add_argument(
        "--final-failure", action="store_true", help="Ask permission to close as failed"
    )
    ack = actions.add_parser(
        "ack-answer", help="Acknowledge the worker answer in its original session"
    )
    ack.add_argument("question", help="Question ID returned by ask")
    ack.add_argument("command", help="Command ID returned by ask")
    ack.add_argument("--proof-file", required=True, help="Private proof path returned by ask")
    ack.add_argument("--node", required=True, help="Original assignment node")
    ack.add_argument("--dispatch", required=True, help="Original assignment dispatch")
    recovery = actions.add_parser(
        "recover", help="Reconcile a run or inspect the project inventory"
    )
    recovery.add_argument("run_id", nargs="?", help="Check and recover this run only")
    recovery.add_argument(
        "--verify-unstarted", metavar="NODE", help="Verify a pilot node has no launch intent"
    )
    recovery.add_argument("--dispatch", help="Exact original dispatch for --verify-unstarted")
    for name in ("drain", "undrain"):
        maintenance = actions.add_parser(name, help="Change maintenance for a named sandbox host")
        maintenance.add_argument("--host", required=True, help="Name from the local hosts registry")
    service = actions.add_parser("serve", help="Drive the host graph until its queue is empty")
    service.add_argument("--service", action="store_true", help="Keep serving the project queue")
    return parser
